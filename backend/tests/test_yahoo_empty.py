import pandas as pd
import pytest

from app.market_data import yahoo
from app.market_data.base import ProviderError


def _df(close):
    cols = pd.MultiIndex.from_product([["A", "B"], ["Close", "Volume"]])
    return pd.DataFrame([[close, 1, close, 1]], columns=cols, index=pd.DatetimeIndex(["2026-12-03"], tz="UTC"))


def test_all_empty_batch_raises(monkeypatch):
    monkeypatch.setattr(yahoo.yf, "download", lambda *a, **k: _df(float("nan")))
    monkeypatch.setattr(yahoo.yf_shared, "_ERRORS", {"A": "Could not resolve host"})
    with pytest.raises(ProviderError, match="Could not resolve host"):
        yahoo._download(["A", "B"], period="1d", interval="1m")


def test_partial_data_passes(monkeypatch):
    monkeypatch.setattr(yahoo.yf, "download", lambda *a, **k: _df(10.0))
    assert not yahoo._download(["A", "B"], period="1d", interval="1m").empty
