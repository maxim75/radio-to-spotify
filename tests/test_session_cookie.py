"""The session cookie carries the Spotify token, so it must not travel over plain HTTP."""
import os

import pytest

os.environ.setdefault("BASIC_AUTH_DISABLED", "true")

import app as app_module
from flask import session


@pytest.mark.parametrize("value", [None, "", "true", "1", "yes", " TRUE "])
def test_the_cookie_is_secure_unless_explicitly_disabled(value):
    assert app_module.session_cookie_secure(value) is True


@pytest.mark.parametrize("value", ["false", "0", "no", "off", " False "])
def test_an_explicit_false_allows_plain_http(value):
    assert app_module.session_cookie_secure(value) is False


def test_an_unrecognised_value_stays_secure():
    # A typo must not quietly send the Spotify token over plain HTTP.
    assert app_module.session_cookie_secure("flase") is True


def test_the_set_cookie_header_carries_secure():
    app = app_module.app
    assert app.config["SESSION_COOKIE_SECURE"] is True

    with app.test_request_context("/"):
        session["probe"] = 1
        response = app.response_class()
        app.session_interface.save_session(app, session, response)

    cookie = response.headers["Set-Cookie"]
    assert "Secure" in cookie
    assert "HttpOnly" in cookie
