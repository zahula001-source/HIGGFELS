import io
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.services import microsoft_recovery as recovery


def test_fviainboxes_pauses_after_typing_before_first_get_email(monkeypatch):
    events = []
    user_input = Mock()
    user_input.first = user_input
    user_input.is_visible.return_value = True
    get_mail = Mock()

    class ReachedFirstClick(Exception):
        pass

    def click(_):
        events.append(("click", None))
        raise ReachedFirstClick()

    get_mail.evaluate.side_effect = click
    page = Mock(url="https://fviainboxes.com/")
    page.is_closed.return_value = False
    page.locator.side_effect = lambda selector: user_input if "#username" in selector else get_mail
    page.wait_for_timeout.side_effect = lambda delay: events.append(("wait", delay))
    monkeypatch.setattr(recovery, "type_like_human", lambda *args, **kwargs: events.append(("typed", None)))
    monkeypatch.setattr(recovery, "install_fviainboxes_notice_guard", lambda page: None)
    monkeypatch.setattr(recovery, "dismiss_fviainboxes_notice", lambda page: None)
    monkeypatch.setattr("app.services.stealth.solve_cloudflare_turnstile", lambda *args, **kwargs: False)

    with pytest.raises(ReachedFirstClick):
        recovery.read_code_in_fviainboxes_tab(SimpleNamespace(pages=[page]), "sample@fviainboxes.com")

    assert events[0] == ("typed", None)
    assert events[-1] == ("click", None)
    assert any(kind == "wait" and delay >= 1000 for kind, delay in events[1:-1])


def test_parse_v1_account():
    account = recovery.parse_microsoft_account("main@example.com|secret|refresh|client")
    assert account is not None
    assert account.email == "main@example.com"
    assert account.client_id == "client"
    assert not account.is_v2


def test_parse_v2_account():
    account = recovery.parse_microsoft_account(
        "main@example.com|secret|refresh|client|backup@wmhotmail.com|123456"
    )
    assert account is not None
    assert account.is_v2
    assert account.recovery_email == "backup@wmhotmail.com"
    assert account.recovery_password == "123456"


def test_roundcube_api_disables_proxy_and_extracts_code(monkeypatch):
    captured = {}

    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

    class Opener:
        def open(self, request, timeout):
            captured["payload"] = json.loads(request.data.decode())
            captured["timeout"] = timeout
            body = {"data": [{"messages": [{"uid": "44", "code": "892073"}]}]}
            return Response(json.dumps(body).encode())

    def fake_build_opener(handler):
        captured["proxies"] = handler.proxies
        return Opener()

    monkeypatch.setattr(recovery.urllib.request, "build_opener", fake_build_opener)
    uids, code = recovery.fetch_roundcube_messages("box@wmhotmail.com", "pw")
    assert captured["proxies"] == {}
    assert captured["payload"] == {
        "mode": "roundcube",
        "data": "box@wmhotmail.com|pw",
    }
    assert uids == {"44"}
    assert code == "892073"
