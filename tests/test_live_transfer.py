"""Private uploads are verified, replayable by offset and readable only on the receiving node."""

import base64
import hashlib
import io
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from one_conv.live import expose, hubclient, remote, transfer


@pytest.fixture
def receiver(monkeypatch):
    monkeypatch.setattr(expose, "relay", lambda: None)
    value = transfer.Receiver()
    yield value
    value.close()


@pytest.fixture
def chunk():
    checksum = hashlib.sha256(b"data").hexdigest()
    return {"method": "POST", "path": f"/0/{checksum}", "body": base64.b64encode(b"data").decode()}


def test_public_endpoint_returns_no_file(receiver, chunk):
    assert receiver.accept({**chunk, "method": "GET"}) == {"status": 403}


def test_wrong_chunk_digest_is_refused(receiver, chunk):
    assert receiver.accept({**chunk, "body": "YmFk"}) == {"status": 400}


def test_repeated_chunk_is_not_appended(receiver, chunk):
    receiver.accept(chunk)
    receiver.accept(chunk)
    assert receiver.verified(hashlib.sha256(b"data").hexdigest()).read() == b"data"


def test_final_digest_is_independent_of_chunk_receipts(receiver, chunk):
    receiver.accept(chunk)
    with pytest.raises(remote.Refused, match="SHA-256"):
        receiver.verified(hashlib.sha256(b"other").hexdigest())


def test_missing_range_is_refused_before_hashing(receiver, chunk):
    receiver.accept({**chunk, "path": chunk["path"].replace("/0/", "/1/")})
    with pytest.raises(remote.Refused, match="incomplete"):
        receiver.verified("missing")


def test_retry_after_a_lost_receipt(monkeypatch):
    upload = Mock(side_effect=[hubclient.HubUnavailable(), {"sha256": hashlib.sha256(b"ok").hexdigest()}])
    monkeypatch.setattr(transfer.time, "sleep", lambda _: None)
    transfer._upload(SimpleNamespace(upload=upload), "id", 1, b"ok")
    assert upload.call_args_list == [upload.call_args, upload.call_args]


def test_python_hub_has_an_explicit_failure(monkeypatch):
    relay = Mock()
    relay.request.side_effect = hubclient.HubRefused(404, "missing")
    monkeypatch.setattr(expose, "relay", lambda: relay)
    with pytest.raises(remote.Refused, match="Worker relay"):
        transfer.Receiver().begin(lambda _: None)


def test_worker_multi_chunk_upload(relay_worker, monkeypatch):
    state = relay_worker.hub()
    target = hubclient.HubClient(relay_worker.url, state.add_token("target"), "target", timeout=40)
    source = hubclient.HubClient(relay_worker.url, state.add_token("source"), "source")
    monkeypatch.setattr(expose, "relay", lambda: target)
    monkeypatch.setattr(remote, "_relay", lambda: source)
    data = b"x" * transfer.CHUNK + b"tail"
    receiver = transfer.Receiver()
    try:
        ident = receiver.begin(lambda _: None)
        transfer.upload(ident, io.BytesIO(data))
        assert receiver.verified(hashlib.sha256(data).hexdigest()).read() == data
    finally:
        receiver.close()
