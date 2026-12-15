import pytest

from radis.core.utils.decision_client import DECISION_GATE
from radis.core.utils.model_spec import ModelSpec


@pytest.fixture(autouse=True)
def decision_model(settings):
    """A configured endpoint, whatever the environment sets. Nothing answers there: tests
    that ask questions bring their own client or transport."""
    settings.DECISION_MODEL_URL = "http://gpu:8000/v1/systemone"
    settings.DECISION_MODEL = ModelSpec("test-model")
    settings.DECISION_MODEL_API_KEY = ""
    settings.DECISION_MODEL_MAX_INPUT_TOKENS = None
    DECISION_GATE.reset()


@pytest.fixture
def labeling_off(settings, decision_model):
    settings.DECISION_MODEL_URL = ""
    settings.DECISION_MODEL = None
