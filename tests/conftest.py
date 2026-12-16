import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

FIXTURES = os.path.join(ROOT, "tests", "fixtures")


@pytest.fixture
def search_fixture():
    def load(name):
        with open(os.path.join(FIXTURES, f"search_{name}.json"), encoding="utf-8") as f:
            return json.load(f)["results"]
    return load
