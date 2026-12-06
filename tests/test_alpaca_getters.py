"""Unit tests for the read-only RPC wrappers the Alpaca bridge revealed (issue #4)."""

from unittest.mock import patch

import pytest

from seestarpy import raw, status

NO_PARAM_GETTERS = [
    ("get_controls", "get_controls"),
    ("scope_get_track_mode", "scope_get_track_mode"),
    ("scope_is_moving", "scope_is_moving"),
    ("scope_get_mode", "scope_get_mode"),
    ("scope_get_pierside", "scope_get_pierside"),
    ("get_focuser_state", "get_focuser_state"),
    ("get_app_state", "get_app_state"),
]


@pytest.mark.parametrize("func_name, method", NO_PARAM_GETTERS)
@patch("seestarpy.raw.send_command")
def test_no_param_getter_sends_bare_method(mock_send, func_name, method):
    mock_send.return_value = {"code": 0, "method": method, "result": {}}
    out = getattr(raw, func_name)()
    mock_send.assert_called_once_with({"method": method})
    assert out == mock_send.return_value


@pytest.mark.parametrize("name", raw.CONTROL_NAMES)
@patch("seestarpy.raw.send_command")
def test_get_control_value_sends_name_as_list(mock_send, name):
    mock_send.return_value = {"code": 0, "result": 80}
    raw.get_control_value(name)
    mock_send.assert_called_once_with(
        {"method": "get_control_value", "params": [name]})


def test_control_names_match_the_bridge():
    assert raw.CONTROL_NAMES == ("Gain", "Exposure", "temperature")


class TestAlpacaEnabled:
    @pytest.mark.parametrize("value, expected", [(True, True), (False, False),
                                                 (1, True), (0, False)])
    @patch("seestarpy.raw.send_command")
    def test_reads_alpaca_enable(self, mock_send, value, expected):
        mock_send.return_value = {"code": 0, "result": {"alpaca_enable": value,
                                                        "exp_ms": {}}}
        assert status.alpaca_enabled() is expected
        mock_send.assert_called_once_with({"method": "get_setting"})

    @patch("seestarpy.raw.send_command")
    def test_none_when_firmware_has_no_setting(self, mock_send):
        mock_send.return_value = {"code": 0, "result": {"exp_ms": {}}}
        assert status.alpaca_enabled() is None

    @pytest.mark.parametrize("resp", [None, "garbage",
                                      {"code": 103, "error": "method not found"}])
    @patch("seestarpy.raw.send_command")
    def test_none_on_unexpected_reply(self, mock_send, resp):
        mock_send.return_value = resp
        assert status.alpaca_enabled() is None
