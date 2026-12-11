"""The diagnostics download is attached to bug reports: no credential may be in it."""

from __future__ import annotations

from homeassistant.components.diagnostics import async_redact_data
from kibble.const import CONF_CORALHUB_TOKEN, CONF_CORALHUB_URL
from kibble.diagnostics import TO_REDACT


def test_the_coralhub_token_option_is_redacted_but_its_url_is_kept() -> None:
    options = {CONF_CORALHUB_TOKEN: "s3cret-token", CONF_CORALHUB_URL: "http://coral:8720", "api_key": "k"}
    out = async_redact_data({"entry_options": options}, TO_REDACT)["entry_options"]
    assert out[CONF_CORALHUB_TOKEN] == "**REDACTED**"
    assert out["api_key"] == "**REDACTED**"
    assert out[CONF_CORALHUB_URL] == "http://coral:8720"
