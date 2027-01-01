import pytest
from django.core.exceptions import ImproperlyConfigured

from radis.settings.base import (
    _int_between,
    _open_unit_interval,
    _optional_env,
    _resolve_decision_model,
    _resolve_decision_model_url,
)

URL = "http://gpu:8000/v1/systemone"


def test_blank_url_switches_labeling_off(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL_URL", "  ")
    monkeypatch.setenv("DECISION_MODEL", "vllm-sr/d3")
    assert _resolve_decision_model_url() == ""
    assert _resolve_decision_model("") is None


@pytest.mark.parametrize(
    "url",
    ["gpu:8000/v1/systemone", "ftp://gpu/x", "http://", "http://gpu:80a0/x", "http://gpu:99999/x"],
)
def test_unusable_url_is_a_boot_error(monkeypatch, url):
    monkeypatch.setenv("DECISION_MODEL_URL", url)
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL_URL"):
        _resolve_decision_model_url()


def test_url_without_a_model_is_a_boot_error(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL", "")
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL"):
        _resolve_decision_model(URL)


def test_model_params_are_parsed(monkeypatch):
    monkeypatch.setenv("DECISION_MODEL", "vllm-sr/d3?seed=1")
    spec = _resolve_decision_model(URL)
    assert spec is not None
    assert (spec.model, spec.params) == ("vllm-sr/d3", {"seed": 1})


@pytest.mark.parametrize("param", ["model=x", "state=x", "state.a=1", "questions=x"])
def test_params_may_not_replace_request_fields(monkeypatch, param):
    monkeypatch.setenv("DECISION_MODEL", f"vllm-sr/d3?{param}")
    with pytest.raises(ImproperlyConfigured, match="DECISION_MODEL"):
        _resolve_decision_model(URL)


@pytest.mark.parametrize("raw", ["0", "65", "x"])
def test_batch_size_out_of_range_names_the_setting(monkeypatch, raw):
    monkeypatch.setenv("LABELING_LABEL_BATCH_SIZE", raw)
    with pytest.raises(ImproperlyConfigured, match="LABELING_LABEL_BATCH_SIZE"):
        _optional_env("LABELING_LABEL_BATCH_SIZE", _int_between(1, 64), 30)


@pytest.mark.parametrize("raw", ["0", "1", "nan", "-0.1"])
def test_threshold_must_lie_strictly_between_0_and_1(raw):
    with pytest.raises(ValueError):
        _open_unit_interval(raw)
