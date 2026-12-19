"""Online clips stay in the kernel until the agent explicitly loads a workspace WAV."""

import hashlib
import io
import json
import urllib.request
from pathlib import Path
from urllib.error import HTTPError

import numpy as np
import pytest
import soundfile

from fl_mcp import sdk, sfx
from fl_mcp.errors import ToolError
from fl_mcp.schemas import Channel, ChannelSound, Note


@pytest.fixture
def audio():
    data = io.BytesIO()
    soundfile.write(data, 0.2 * np.sin(np.arange(12000) / 10), 48000, format="MP3")
    return data.getvalue()


def test_search_is_explicit_and_ranks_exact_names_without_downloading(monkeypatch):
    calls = []

    def fetch(path):
        calls.append(path)
        return b"""
        <a class="instant-link" href="/en/instant/mix/">A pop &amp; click remix</a>
        <a class="instant-link other" href="/en/instant/pop-1/">POP &amp; <b>Click!</b></a>
        <a class="instant-link" href="/en/instant/pop-1/">duplicate</a>
        <a class="instant-link" href="/en/instant/pop-2/">Pop &amp; click</a>
        <a class="instant-link" href="//elsewhere.invalid/en/instant/skip/">Pop &amp; click</a>
        """

    monkeypatch.setattr(sfx, "_get", fetch)
    fl = sdk.FL(None)
    hits = fl.search_sfx("  pop & click  ", limit=2)
    assert [h.title for h in hits] == ["POP & Click!", "Pop & click"]
    assert hits[0].source == "https://www.myinstants.com/en/instant/pop-1/"
    assert hits[0].rights == "unverified"
    assert calls == ["/en/search/?name=pop+%26+click"]


@pytest.mark.parametrize(("query", "limit"), [(" ", 2), ("x", 2), ("ok", 0), ("ok", True), (None, 2)])
def test_invalid_search_stays_offline(monkeypatch, query, limit):
    monkeypatch.setattr(sfx, "_get", lambda path: pytest.fail(path))
    with pytest.raises(ToolError, match=r"fl\.search_sfx"):
        sdk.FL(None).search_sfx(query, limit=limit)


def test_no_matches_is_distinct_from_an_unreadable_response(monkeypatch):
    def missing(self, url, **kwargs):
        page = b'<h2>No results for "missing"</h2><a class="instant-link" href="/en/instant/loud/">Popular</a>'
        raise HTTPError(url, 404, "Not Found", {}, io.BytesIO(page))

    fl = sdk.FL(None)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", missing)
    assert fl.search_sfx("missing") == []
    with pytest.raises(ValueError, match="404"):
        sfx.SoundEffect(title="gone", source="https://www.myinstants.com/en/instant/gone/").download()
    monkeypatch.setattr(sfx, "_get", lambda path: b"<title>Unavailable</title>")
    with pytest.raises(ValueError, match="no readable"):
        fl.search_sfx("missing")


def test_oversized_response_is_rejected_before_decoding(monkeypatch):
    monkeypatch.setattr(sfx, "MAX_AUDIO_BYTES", 8)
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda *a, **kw: io.BytesIO(b"x" * 9))
    with pytest.raises(ValueError, match="exceeds 8 bytes"):
        sfx._get("/media/sounds/pop.mp3", audio=True)


def test_twenty_selected_clips_load_on_separate_tracks_of_an_existing_beat(
    monkeypatch, tmp_path, audio, fake_session
):
    monkeypatch.chdir(tmp_path)
    selected = []

    def fetch(path, *, audio=False):
        if audio:
            selected.append(path)
            return mp3
        if path.startswith("/en/search/"):
            return "".join(
                f'<a class="instant-link" href="/en/instant/pop-{i}/">Pop {i}</a>' for i in range(20)
            ).encode()
        slug = path.split("/")[-2]
        return f'<a href="/media/sounds/{slug}.mp3" download>Download</a>'.encode()

    mp3 = audio
    channels = [Channel(index=0, name="Kick")]

    def add(sound, audio):
        assert audio[:4] == b"RIFF"
        index = len(channels)
        name = Path(sound).stem
        channels.append(Channel(index=index, name=name))
        return ChannelSound(channel=index, name=name, kind="sample", sound=sound)

    monkeypatch.setattr(sfx, "_get", fetch)
    monkeypatch.setattr(fake_session, "channel_names", lambda: channels)
    monkeypatch.setattr(fake_session, "live_channels", lambda: channels)
    monkeypatch.setattr(fake_session, "add_channel", add)
    fl = sdk.connect(fake_session)
    pattern = fl.pattern()
    kick = Note(60, 0, 1)
    pattern.track(0).write([kick])
    hits = fl.search_sfx("pop")
    assert len(hits) == 20 and not selected
    for i, hit in enumerate(hits):
        path = hit.download()
        samples, rate = fl.read_wav(path)
        assert rate == 48000 and np.max(np.abs(samples)) > 0.1
        assert path.is_relative_to(tmp_path.resolve())
        record = json.loads(path.with_name("source.json").read_text(encoding="utf-8"))
        assert record["source"] == hit.source and record["rights"] == "unverified"
        assert record["sha256"] == hashlib.sha256(path.read_bytes()).hexdigest()
        channel = fl.channels.add(path)
        assert channel.index == i + 1
        pattern.track(channel.index).write([Note(60, i / 4, 0.25)])
    assert selected == [f"/media/sounds/pop-{i}.mp3" for i in range(20)]
    assert pattern.track(0).notes() == [kick]
    for i in range(20):
        assert pattern.track(i + 1).notes() == [Note(60, i / 4, 0.25)]


@pytest.mark.parametrize("link", ["//other.invalid/loud.mp3", "/media/sounds/../x.mp3", "/media/sounds/a.exe"])
def test_only_the_advertised_same_site_mp3_is_fetched(monkeypatch, link):
    def fetch(path):
        assert path == "/en/instant/pop/"
        return f'<a href="/media/sounds/play.mp3">Listen</a><a href="{link}" download>Save</a>'.encode()

    monkeypatch.setattr(sfx, "_get", fetch)
    with pytest.raises(ValueError, match="no MP3 download"):
        sfx.SoundEffect(title="pop", source="https://www.myinstants.com/en/instant/pop/").download()


def test_download_rejects_a_forged_page_even_with_a_real_title(monkeypatch):
    monkeypatch.setattr(sfx, "_get", lambda path: pytest.fail(path))
    with pytest.raises(ValueError, match="search_sfx"):
        sfx.SoundEffect(title="pop", source="https://other.invalid/en/instant/pop/").download()


def test_malformed_or_oversized_audio_does_not_create_workspace_files(tmp_path, monkeypatch, audio):
    monkeypatch.chdir(tmp_path)
    hit = sfx.SoundEffect(title="../../pop", source="https://www.myinstants.com/en/instant/pop/")
    mp3 = b"<html>Not audio</html>"

    def fetch(path, *, audio=False):
        return mp3 if audio else b'<a download href="/media/sounds/pop.mp3">Download</a>'

    monkeypatch.setattr(sfx, "_get", fetch)
    with pytest.raises(ValueError, match="decode"):
        hit.download()
    mp3 = audio
    monkeypatch.setattr(sfx, "MAX_AUDIO_BYTES", len(mp3) + 1)
    with pytest.raises(ValueError, match="too large"):
        hit.download()
    assert not list(tmp_path.iterdir())


def test_commons_defers_audio_and_keeps_license_information_separate_from_rights(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    calls = []
    media = "/wikipedia/commons/1/1a/Field_Recording.ogg"
    info = {"url": "https://upload.wikimedia.org" + media + "?tracking=ignored",
            "descriptionurl": "https://commons.wikimedia.org/wiki/File:Field_Recording.ogg",
            "size": 1000, "extmetadata": {"LicenseShortName": {"value": "CC BY 4.0"}}}
    pages = [{"index": i, "title": "File:Field Recording.ogg", "imageinfo": [info | change]}
             for i, change in enumerate([{"url": "https://evil.invalid" + media}, {},
                                         {"size": sfx.MAX_AUDIO_BYTES + 1}, {"url": "file:///movie.wav"}])]

    def fetch(path, *, host, audio=False):
        calls.append((host, path, audio))
        if host == "https://commons.wikimedia.org":
            return json.dumps({"query": {"pages": pages}}).encode()
        blob = io.BytesIO()
        soundfile.write(blob, np.sin(np.arange(2000) / 5), 48000, format="OGG", subtype="VORBIS")
        return blob.getvalue()

    monkeypatch.setattr(sfx, "_get", fetch)
    fl = sdk.FL(None)
    hit, = fl.search_sfx("door & bell", provider="commons")
    assert len(calls) == 1 and "door+%26+bell" in calls[0][1] and not calls[0][2]
    assert hit.reported_license == "CC BY 4.0" and hit.rights == "unverified"
    path = hit.download()
    assert calls[-1] == ("https://upload.wikimedia.org", media, True)
    clip = fl.sample(path)
    assert clip.rate == 48000 and clip.source["source"] == info["descriptionurl"]
    assert clip.source["reported_license"] == "CC BY 4.0"
    with pytest.raises(ValueError, match="Commons result"):
        hit.model_copy(update={"media": "//evil.invalid/clip.wav"}).download()
    assert len(calls) == 2


def test_unknown_provider_stays_offline_and_commons_outage_is_not_an_empty_search(monkeypatch):
    fl = sdk.FL(None)
    monkeypatch.setattr(sfx, "_get", lambda *a, **kw: pytest.fail("unexpected request"))
    with pytest.raises(ToolError, match="commons"):
        fl.search_sfx("bell", provider="http://example.org")
    monkeypatch.setattr(sfx, "_get", lambda *a, **kw: b'{"error":{"code":"busy"}}')
    with pytest.raises(ValueError, match="busy"):
        fl.search_sfx("bell", provider="commons")
