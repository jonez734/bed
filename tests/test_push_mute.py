"""The live push skips a member's muted channels. Mute affects only the push, never the stored message."""

import pytest

from bed.api import message as bm


@pytest.mark.parametrize("muted,expected_sent", [(True, False), (False, True)])
def test_a_notify_is_skipped_only_for_a_muted_channel(monkeypatch, muted, expected_sent):
    monkeypatch.setattr(bm, "_channel_muted", lambda channel, moniker: muted)
    assert bm.should_push(channel="empyre:global", moniker="ada") is expected_sent


def test_a_missing_channel_is_pushed_as_before(monkeypatch):
    monkeypatch.setattr(bm, "_channel_muted", lambda channel, moniker: True)
    assert bm.should_push(channel=None, moniker="ada") is True


def test_a_mute_lookup_failure_pushes_rather_than_hides(monkeypatch):
    def boom(channel, moniker):
        raise RuntimeError("db down")

    monkeypatch.setattr(bm, "_channel_muted", boom)
    assert bm.should_push(channel="empyre:global", moniker="ada") is True
