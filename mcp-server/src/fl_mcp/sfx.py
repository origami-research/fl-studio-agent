"""Name search and selective sample import inside the run kernel.

Only the chosen result's advertised MP3 is read. Neither URLs nor remote file
names are passed through the FL session or interpreted as workspace paths.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import ssl
import tempfile
import urllib.request
import wave
from html.parser import HTMLParser
from pathlib import Path
from typing import Literal
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit

import truststore
from pydantic import BaseModel

from . import __version__
from .fl.bridge import DOWNLOAD_ERRORS, DOWNLOAD_TIMEOUT_SECONDS
from .kernel.wire import MAX_AUDIO_BYTES

_SITE = "https://www.myinstants.com"
_COMMONS = "https://commons.wikimedia.org"
_UPLOAD = "https://upload.wikimedia.org"
_MEDIA = re.compile(r"/wikipedia/commons/[0-9a-f]/[0-9a-f]{2}/[\w.()%~-]+\.(?:wav|ogg|oga|flac|mp3)", re.I)
_SEARCH = "/en/search/?"
_PAGE = re.compile(r"/en/instant/([a-zA-Z0-9_-]+)/")
_MP3 = re.compile(r"/media/sounds/[a-zA-Z0-9_.-]+\.mp3")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _get(path: str, *, audio: bool = False, host: str = _SITE) -> bytes:
    limit = MAX_AUDIO_BYTES if audio else 1 << 20  # A search results page is about 100 KiB.
    tls = urllib.request.HTTPSHandler(context=truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT))
    client = urllib.request.build_opener(tls, _NoRedirect())
    client.addheaders = [("User-Agent", f"fl-studio-agent/{__version__} (https://musicarena.io/mcp)")]
    try:
        try:
            response = client.open(host + path, timeout=DOWNLOAD_TIMEOUT_SECONDS)
        except HTTPError as exc:
            # Empty searches are 404s with a normal results page. Check the page below.
            if exc.code != 404 or not path.startswith(_SEARCH):
                exc.close()
                raise
            response = exc
        with response:
            data = response.read(limit + 1)
    except DOWNLOAD_ERRORS as exc:
        raise ValueError(f"{host} request failed: {exc}") from None
    if len(data) > limit:
        raise ValueError(f"{host} response exceeds {limit} bytes")
    return data


class _Links(HTMLParser):
    """Read result titles and links, never scripts, recommendations or button handlers."""

    def __init__(self, page: bytes) -> None:
        super().__init__()
        self.results: dict[str, str] = {}
        self.media: str | None = None
        self._href: str | None = None
        self._title: list[str] = []
        self.empty = False
        self.feed(page.decode("utf-8"))
        self.close()

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        fields = dict(attrs)
        href = fields.get("href") or ""
        self._href = None
        if "instant-link" in (fields.get("class") or "").split() and _PAGE.fullmatch(href):
            self._href = href
            self._title.clear()
        elif "download" in fields and _MP3.fullmatch(href):
            self.media = href

    def handle_data(self, data):
        if self._href:
            self._title.append(data)
        elif data.lstrip().startswith("No results for "):
            self.empty = True

    def handle_endtag(self, tag):
        if tag == "a" and self._href:
            title = " ".join("".join(self._title).split())
            if title:
                self.results.setdefault(self._href, title)
            self._href = None


def _wav(data: bytes, *, commons: bool = False) -> bytes:
    """Bound the decoded file too. Only local PCM reaches the existing workspace loader."""
    import soundfile

    out = io.BytesIO()
    try:
        with soundfile.SoundFile(io.BytesIO(data)) as src:
            formats = ("MP3", "OGG", "FLAC", "WAV", "WAVEX") if commons else ("MP3",)
            if src.format not in formats or src.channels not in (1, 2):
                raise ValueError("Expected a supported mono or stereo recording")
            with wave.open(out, "wb") as dest:
                dest.setparams((src.channels, 2, src.samplerate, 0, "NONE", ""))
                dest.writeframesraw(b"")  # Include the header in the byte limit.
                for block in src.blocks(blocksize=8192, dtype="int16"):
                    if out.tell() + block.nbytes > MAX_AUDIO_BYTES:
                        raise ValueError("The decoded sound is too large to load into FL")
                    dest.writeframesraw(block.astype("<i2", copy=False).tobytes())
                if not dest.getnframes():
                    raise ValueError("The recording has no audio")
    except (RuntimeError, wave.Error) as exc:
        raise ValueError(f"Could not decode the recording: {exc}") from None
    return out.getvalue()


class SoundEffect(BaseModel, frozen=True):
    """A community upload. download() returns the path of a WAV in the workspace."""

    title: str
    source: str
    rights: Literal["unverified"] = "unverified"
    reported_license: str | None = None
    license_url: str | None = None
    media: str | None = None

    def download(self) -> Path:
        """Download this result into a fresh folder with a source record beside the WAV."""
        if self.media is not None:
            if not self.source.startswith(_COMMONS + "/wiki/File:") or not _MEDIA.fullmatch(self.media):
                raise ValueError("Choose a Wikimedia Commons result from fl.search_sfx")
            wav = _wav(_get(self.media, audio=True, host=_UPLOAD), commons=True)
        else:
            wav = self._instant()
        folder = Path(tempfile.mkdtemp(prefix="sfx-", dir=Path.cwd()))
        # FL accepts 100 characters including the prefix and extension.
        slug = re.sub(r"[^a-zA-Z0-9_-]+", "-", self.source.rstrip("/").split("/")[-1])
        path = folder / f"sfx-{slug[:92]}.wav"
        source = {**self.model_dump(), "file": path.name, "sha256": hashlib.sha256(wav).hexdigest()}
        (folder / "source.json").write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
        path.write_bytes(wav)
        return path

    def _instant(self) -> bytes:
        match = _PAGE.fullmatch(self.source.removeprefix(_SITE))
        if not match or self.source != _SITE + match[0]:
            raise ValueError("Choose a result from fl.search_sfx")
        media = _Links(_get(match[0])).media
        if not media:
            raise ValueError("This result has no MP3 download. Choose another result.")
        return _wav(_get(media, audio=True))


def commons(query: str, limit: int) -> list[SoundEffect]:
    """Search audio files, retaining the source's declaration separately from clearance."""
    params = dict(action="query", generator="search", gsrnamespace=6, gsrsearch=query + " filetype:audio",
                  gsrlimit=limit, prop="imageinfo", iiprop="url|size|extmetadata",
                  iiextmetadatafilter="LicenseShortName|LicenseUrl", format="json", formatversion=2)
    result = json.loads(_get("/w/api.php?" + urlencode(params), host=_COMMONS))
    if "error" in result:
        raise ValueError(f"Commons search failed ({result['error']['code']}). Try again later.")
    hits = []
    for page in sorted(result.get("query", {}).get("pages", []), key=lambda p: p["index"]):
        if not page.get("imageinfo"):
            continue
        info = page["imageinfo"][0]
        url = urlsplit(info["url"])
        source = info["descriptionurl"]
        if (url.scheme != "https" or url.netloc != "upload.wikimedia.org" or not _MEDIA.fullmatch(url.path)
                or info["size"] > MAX_AUDIO_BYTES or not source.startswith(_COMMONS + "/wiki/File:")):
            continue
        metadata = info.get("extmetadata", {})
        hits.append(SoundEffect(title=page["title"].removeprefix("File:"), source=source, media=url.path,
                                reported_license=metadata.get("LicenseShortName", {}).get("value"),
                                license_url=metadata.get("LicenseUrl", {}).get("value")))
    return hits[:limit]


def search(query: str, limit: int) -> list[SoundEffect]:
    page = _Links(_get(_SEARCH + urlencode({"name": query})))
    if page.empty:
        return []
    if not page.results:
        raise ValueError("Myinstants returned no readable search results. Try a local sample with fl.sounds.")

    # Preserve the site's order within each tier so equally named variants stay selectable.
    def words(name: str) -> list[str]:
        return re.findall(r"\w+", name.casefold())

    wanted = words(query)
    ranked = sorted(page.results.items(), key=lambda item: words(item[1]) != wanted)
    return [SoundEffect(title=title, source=_SITE + href) for href, title in ranked[:limit]]
