"""Henter markedsdata.

- Kurser og volum: Yahoo Finance via yfinance
- Splitter: Yahoo, i samme nedlasting som kursene
- Antall utestående aksjer over tid (for markedsvekter i Black–Litterman): Yahoo,
  mellomlagret i state/aksjer_historikk.json
- Risikofri rente: 3 mnd. NIBOR (effektiv) fra SSB tabell 10701
"""
from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

log = logging.getLogger(__name__)


@dataclass
class MarketData:
    adj: pd.DataFrame        # utbytte- og splittjustert sluttkurs (for avkastning)
    close: pd.DataFrame      # sluttkurs uten utbyttejustering (for omsetning og markedsverdi)
    volume: pd.DataFrame     # antall aksjer omsatt
    bench: pd.Series         # referanseindeks (OSEBX GI)
    shares: dict             # ticker → antall aksjer over tid, på samme splittgrunnlag som kursene
    rf_annual: pd.Series     # risikofri rente per handelsdag, årlig effektiv
    rf_source: str
    missing: list[str] = field(default_factory=list)  # tickere uten data


# ───────────────────────── Yahoo ─────────────────────────

def _download_chunk(tickers: list[str], start: str) -> pd.DataFrame:
    import yfinance as yf

    last_err = None
    for attempt in range(4):
        try:
            df = yf.download(
                tickers, start=start, auto_adjust=False, actions=True,
                progress=False, group_by="column", threads=True, timeout=30,
            )
            if df is not None and not df.empty:
                return df
        except Exception as e:  # yfinance kaster mange ulike feil
            last_err = e
        wait = 5 * (attempt + 1)
        log.warning("Yahoo-nedlasting feilet (forsøk %d), prøver igjen om %ds: %s", attempt + 1, wait, last_err)
        time.sleep(wait)
    raise RuntimeError(f"Klarte ikke å hente kurser fra Yahoo: {last_err}")


def _field(df: pd.DataFrame, name: str, tickers: list[str]) -> pd.DataFrame:
    if isinstance(df.columns, pd.MultiIndex):
        out = df[name]
    else:  # én ticker
        out = df[[name]].rename(columns={name: tickers[0]})
    return out.reindex(columns=tickers)


def download_prices(tickers: list[str], bench_ticker: str, start: str):
    frames = {"Adj Close": [], "Close": [], "Volume": [], "Stock Splits": []}
    chunk = 25
    for i in range(0, len(tickers), chunk):
        part = tickers[i:i + chunk]
        df = _download_chunk(part, start)
        for k in frames:
            if k == "Stock Splits" and k not in df.columns.get_level_values(0):
                frames[k].append(pd.DataFrame(index=df.index, columns=part, dtype=float))
                continue
            frames[k].append(_field(df, k, part))
    adj, close, vol, spl = (pd.concat(frames[k], axis=1) for k in ("Adj Close", "Close", "Volume", "Stock Splits"))

    bdf = _download_chunk([bench_ticker], start)
    bench = _field(bdf, "Close", [bench_ticker])[bench_ticker]
    return adj, close, vol, bench, splits_from_frame(spl)


def splits_from_frame(spl: pd.DataFrame) -> dict:
    """Gjør Yahoos «Stock Splits»-kolonne (0 = ingen splitt) om til ticker → Series(dato → forhold)."""
    out = {}
    for t in spl.columns:
        s = pd.to_numeric(spl[t], errors="coerce")
        s = s[(s > 0) & np.isfinite(s) & (s != 1)]
        if len(s):
            s.index = pd.DatetimeIndex(s.index).tz_localize(None).normalize()
            out[t] = s.groupby(level=0).prod().astype(float)
    return out


# ───────────────────────── Antall aksjer over tid ─────────────────────────
#
# Yahoo rapporterer antall aksjer slik det var på hver dato, uten å justere for senere
# splitter og spleiser. Kursene fra Yahoo er derimot splittjustert bakover i tid.
# shares_on_price_basis() regner antallet om til samme grunnlag som kursene.

SPLITTVINDU_DAGER = 60  # Yahoo bytter av og til grunnlag for antallet noen dager før eller etter splitten


def clean_shares(raw: pd.Series) -> pd.Series:
    """Én verdi per dato (median ved flere). For å holde mellomlageret lite beholdes bare
    de tre første og den siste observasjonen i hver periode med uendret antall. Det endrer
    ikke medianen av de tre siste observasjonene, som modellen bruker."""
    s = pd.to_numeric(pd.Series(raw), errors="coerce").dropna()
    s = s[s > 0]
    if s.empty:
        return pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    idx = pd.DatetimeIndex(s.index)
    if idx.tz is not None:
        idx = idx.tz_localize(None)
    s.index = idx.normalize()
    s = s.groupby(level=0).median().sort_index()
    run = s.ne(s.shift()).cumsum()
    pos = s.groupby(run).cumcount()
    last = run.ne(run.shift(-1))
    return s[(pos < 3) | last].astype(float)


def shares_on_price_basis(raw: pd.Series, splits: pd.Series | None) -> pd.Series:
    """Regner Yahoos antall aksjer om til samme splittgrunnlag som de justerte kursene.

    Et antall observert før en splitt ganges med splittforholdet. Nær en splitt
    (± SPLITTVINDU_DAGER) har Yahoo av og til allerede byttet grunnlag, eller ikke byttet
    ennå. Der velges det grunnlaget som ligger nærmest forrige verdi. Bare tidligere
    verdier brukes, så ingenting fra etter observasjonsdatoen påvirker resultatet.
    """
    if raw is None or len(raw) == 0:
        return pd.Series(dtype=float)
    spl = splits if splits is not None and len(splits) else pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    win = pd.Timedelta(days=SPLITTVINDU_DAGER)
    out, prev = [], None
    for d, n in raw.sort_index().items():
        val = float(n) * float(spl[spl.index > d].prod())
        if prev is not None:
            for sd, k in spl.items():
                if abs(sd - d) <= win:
                    alt = val / k if d < sd else val * k
                    if abs(np.log(alt / prev)) < abs(np.log(val / prev)):
                        val = alt
        out.append(val)
        prev = val
    return pd.Series(out, index=raw.sort_index().index, dtype=float)


def _fetch_shares_one(ticker: str, start: str) -> pd.Series:
    import yfinance as yf
    raw = yf.Ticker(ticker).get_shares_full(start=start)
    if raw is None or len(raw) == 0:
        return pd.Series(dtype=float)
    return clean_shares(raw)


def fetch_shares_history(tickers: list[str], cache_path: Path, start: str, max_age_days: int = 30,
                         fetch=_fetch_shares_one) -> dict:
    """Antall aksjer over tid, mellomlagret i state/. Hver aksje hentes på nytt når lagret
    versjon er eldre enn max_age_days, så den daglige kjøringen henter lite eller ingenting."""
    cache = {}
    if cache_path.exists():
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
    today = date.today()
    changed = False
    for t in tickers:
        entry = cache.get(t)
        if entry and (today - date.fromisoformat(entry["hentet"])).days <= max_age_days:
            continue
        try:
            s = fetch(t, start)
        except Exception as e:  # behold gammel verdi fremfor ingenting
            log.info("Fant ikke historisk antall aksjer for %s: %s", t, e)
            continue
        cache[t] = {"hentet": today.isoformat(),
                    "aksjer": {d.strftime("%Y-%m-%d"): int(round(v)) for d, v in s.items()}}
        changed = True
        time.sleep(0.2)
    if changed:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        # én linje per aksje gir små og lesbare endringer i git
        lines = [f" {json.dumps(t)}: {json.dumps(cache[t], separators=(',', ':'))}" for t in sorted(cache)]
        cache_path.write_text("{\n" + ",\n".join(lines) + "\n}\n", encoding="utf-8")

    out = {}
    for t in tickers:
        a = cache.get(t, {}).get("aksjer", {})
        if a:
            out[t] = pd.Series({pd.Timestamp(d): float(v) for d, v in a.items()}).sort_index()
    return out


# ───────────────────────── Rensing ─────────────────────────

def clean_prices(adj, close, vol, bench):
    """Justerer alle serier til OSEBX sine handelsdager og fjerner åpenbare datafeil."""
    bench = bench.dropna()
    bench = bench[~bench.index.duplicated()]
    idx = bench.index

    def align(df):
        df = df[~df.index.duplicated()]
        return df.reindex(idx)

    adj, close, vol = align(adj), align(close), align(vol)

    # Siste rad kan være ufullstendig dersom Yahoo ikke har oppdatert alle aksjer ennå
    if len(adj) > 1 and adj.iloc[-1].notna().mean() < 0.5 * adj.iloc[-2].notna().mean():
        adj, close, vol, bench = adj.iloc[:-1], close.iloc[:-1], vol.iloc[:-1], bench.iloc[:-1]

    # Fjern enkeltstående kurs-«spikes» (feil hos Yahoo): stor bevegelse som reverseres dagen etter
    r = adj.pct_change(fill_method=None)
    up_down = (r > 0.5) & (r.shift(-1) < -0.33)
    down_up = (r < -0.4) & (r.shift(-1) > 0.66)
    bad = up_down | down_up
    if bad.to_numpy().any():
        log.warning("Fjerner %d mistenkelige kurspunkter", int(bad.to_numpy().sum()))
        adj = adj.mask(bad)
        close = close.mask(bad)

    # Fyll korte hull (maks 5 dager) – lengre hull betyr at aksjen ikke handlet
    adj = adj.ffill(limit=5)
    close = close.ffill(limit=5)
    vol = vol.fillna(0)

    missing = [c for c in adj.columns if adj[c].notna().sum() == 0]
    keep = [c for c in adj.columns if c not in missing]
    return adj[keep], close[keep], vol[keep], bench, missing


# ───────────────────────── Risikofri rente ─────────────────────────

_MONTHS = ["januar", "februar", "mars", "april", "mai", "juni", "juli",
           "august", "september", "oktober", "november", "desember"]
SSB_BASE = "https://data.ssb.no/api/pxwebapi/v2/tables/10701"


def _jsonstat_to_frame(js: dict) -> pd.DataFrame:
    ids, sizes = js["id"], js["size"]
    cats = []
    for d in ids:
        idx = js["dimension"][d]["category"]["index"]
        codes = sorted(idx, key=idx.get) if isinstance(idx, dict) else list(idx)
        cats.append(codes)
    values = js["value"]
    if isinstance(values, dict):  # sparse format
        values = [values.get(str(i)) for i in range(int(np.prod(sizes)))]
    rows = []
    for flat, v in enumerate(values):
        pos = np.unravel_index(flat, sizes)
        rows.append([cats[k][p] for k, p in enumerate(pos)] + [v])
    return pd.DataFrame(rows, columns=ids + ["verdi"])


def fetch_nibor_ssb() -> pd.Series:
    """Månedlig 3 mnd. NIBOR (effektiv, prosent) fra SSB. Returnerer desimal per månedsstart."""
    meta = requests.get(f"{SSB_BASE}/metadata", params={"lang": "no", "outputFormat": "json-stat2"}, timeout=30)
    meta.raise_for_status()
    m = meta.json()
    params = {"lang": "no", "outputFormat": "json-stat2"}
    nibor_dim = None
    for d in m["id"]:
        labels = m["dimension"][d]["category"].get("label", {})
        hit = [code for code, lab in labels.items() if "nibor" in str(lab).lower()]
        if hit and nibor_dim is None:
            nibor_dim = d
            params[f"valueCodes[{d}]"] = hit[0]
        elif d.lower() in ("tid", "time"):
            params[f"valueCodes[{d}]"] = "*"
        else:
            codes = list(labels) or ["*"]
            params[f"valueCodes[{d}]"] = codes[0]
    if nibor_dim is None:
        raise RuntimeError("Fant ikke NIBOR i SSB-tabell 10701")

    resp = requests.get(f"{SSB_BASE}/data", params=params, timeout=30)
    resp.raise_for_status()
    df = _jsonstat_to_frame(resp.json())
    time_col = next(c for c in df.columns if c.lower() in ("tid", "time"))
    df = df.dropna(subset=["verdi"])
    df["dato"] = pd.PeriodIndex(df[time_col].str.replace("M", "-"), freq="M").to_timestamp()
    s = df.set_index("dato")["verdi"].astype(float).sort_index() / 100.0
    if s.empty:
        raise RuntimeError("SSB returnerte ingen NIBOR-verdier")
    return s


def build_rf(dates: pd.DatetimeIndex, cfg_rf: dict) -> tuple[pd.Series, str]:
    fixed = float(cfg_rf["fast_rente"])
    if cfg_rf.get("kilde", "ssb") == "ssb":
        try:
            monthly = fetch_nibor_ssb()
            # månedssnittet er først kjent når måneden er over → brukes fra neste måned (ingen tjuvkikk)
            known = monthly.copy()
            known.index = known.index + pd.offsets.MonthBegin(1)
            daily = known.reindex(known.index.union(dates)).ffill().reindex(dates)
            daily = daily.fillna(fixed)  # før serien starter
            last = monthly.index[-1]
            return daily, f"3 mnd. NIBOR fra SSB, {_MONTHS[last.month - 1]} {last.year}"
        except Exception as e:
            log.warning("Kunne ikke hente NIBOR fra SSB (%s). Bruker fast rente %.2f %%.", e, fixed * 100)
            return pd.Series(fixed, index=dates), "fast rente fra config.yaml fordi SSB ikke svarte"
    return pd.Series(fixed, index=dates), "fast rente fra config.yaml"


# ───────────────────────── Samlet ─────────────────────────

def load_market_data(cfg, state_dir: Path) -> MarketData:
    tickers = cfg.tickers
    bench_t = cfg["referanseindeks"]["ticker"]
    log.info("Laster ned kurser for %d kandidater + %s", len(tickers), bench_t)
    adj, close, vol, bench, splits = download_prices(tickers, bench_t, cfg["data"]["startdato"])
    adj, close, vol, bench, missing = clean_prices(adj, close, vol, bench)
    if missing:
        log.warning("Ingen data fra Yahoo for: %s", ", ".join(missing))
    if len(adj.columns) < 10:
        raise RuntimeError("For få aksjer med data – avbryter så forrige versjon av siden blir stående.")
    stale = (pd.Timestamp.today().normalize() - bench.index[-1]).days
    if stale > 10:
        raise RuntimeError(f"Siste kurs er {stale} dager gammel – Yahoo ser ut til å ha problemer.")

    shares = fetch_shares_history(list(adj.columns), state_dir / "aksjer_historikk.json", cfg["data"]["startdato"])
    shares = {t: shares_on_price_basis(s, splits.get(t)) for t, s in shares.items()}
    rf, rf_src = build_rf(adj.index, cfg["risikofri_rente"])
    return MarketData(adj, close, vol, bench, shares, rf, rf_src, missing)


# ───────────────────────── Demo-data (uten nett) ─────────────────────────

def synthetic_market_data(cfg, seed: int = 7) -> MarketData:
    """Syntetiske data med sektorfaktorer, brukt til å teste hele løypa lokalt."""
    rng = np.random.default_rng(seed)
    tickers = cfg.tickers
    sectors = cfg.candidates["sektor"]
    dates = pd.bdate_range(cfg["data"]["startdato"], pd.Timestamp.today().normalize() - pd.Timedelta(days=1))
    n, T = len(tickers), len(dates)

    mkt = rng.normal(0.0004, 0.010, T)
    sec_names = sorted(sectors.unique())
    sec_f = {s: rng.normal(0, 0.007, T) for s in sec_names}
    betas = rng.uniform(0.6, 1.4, n)
    alphas = rng.normal(0.0001, 0.00025, n)
    idio = rng.uniform(0.008, 0.025, n)
    rets = np.empty((T, n))
    for j, t in enumerate(tickers):
        rets[:, j] = alphas[j] + betas[j] * mkt + sec_f[sectors[t]] + rng.normal(0, idio[j], T)
    adj = pd.DataFrame(100 * np.exp(np.cumsum(np.log1p(rets), axis=0)), index=dates, columns=tickers)
    # noen aksjer noteres sent (IPO) og én har ingen data
    for j in rng.choice(n, 8, replace=False):
        adj.iloc[: rng.integers(300, 3000), j] = np.nan
    adj.iloc[:, -1] = np.nan
    close = adj * 0.9
    size = np.exp(rng.normal(0, 1.3, n))
    vol = pd.DataFrame(rng.lognormal(0, 0.5, (T, n)) * size * 1e5, index=dates, columns=tickers)
    vol = vol.where(adj.notna(), 0)
    bench_r = mkt + 0.00005
    bench = pd.Series(1000 * np.exp(np.cumsum(np.log1p(bench_r))), index=dates)
    adj, close, vol, bench, missing = clean_prices(adj, close, vol, bench)
    shares = {t: pd.Series([size[j] * 1e8], index=[adj.index[0]]) for j, t in enumerate(tickers) if t in adj.columns}
    rf = pd.Series(0.03, index=adj.index)
    return MarketData(adj, close, vol, bench, shares, rf, "demodata", missing)
