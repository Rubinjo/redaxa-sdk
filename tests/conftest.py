import pytest
from redaxa_recognizer import Recognizer, Settings

from redaxa import Redaxa


@pytest.fixture
def engine():
    return Recognizer(Settings(model=None))


@pytest.fixture
def client(engine, monkeypatch):
    monkeypatch.delenv("REDAXA_API_KEY", raising=False)
    with Redaxa.local(engine) as client:
        yield client
