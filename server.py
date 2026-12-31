"""Local server for the reader.

On startup it serves the library: a page in the browser with one folder per
book, where new PDFs can also be added, either chosen from a folder or by
pasting their path. While it runs it synthesizes with Piper whichever paragraph
the browser asks for: the same path speak() takes in the terminal (build the
WAV, play it, throw it away), except the WAV never touches the disk now and
goes back and forth in memory.

    python server.py                    -> the library, in the browser
    python server.py book.pdf           -> that one, from the first page
    python server.py book.pdf 26        -> skipping the table of contents
    python server.py book.pdf 26 -r     -> rebuilding the html

The server knows nothing about the book itself: it receives the text of a
paragraph over POST /tts and hands back audio. Everything about which paragraph
comes next lives in the JavaScript of template.py.
"""

import io
import json
import os
import platform
import re
import shutil
import sys
import threading
import time
import urllib.request
import wave
import webbrowser
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer, SimpleHTTPRequestHandler
from urllib.parse import parse_qs, quote, urlsplit

import lameenc
from piper import PiperVoice

# import translate
# The translation add-on (translate.py) is personal: it stays on this computer,
# out of git and out of the published program. Without it the reader works the
# same, with no translate button and no /translate routes.
try:
    import translate
except ImportError:
    class translate:  # noqa: N801 -- stands in for the missing module
        ENABLED = False

        @staticmethod
        def warm_up(_ensure_voice):
            pass
# from book import VOICES, DEFAULT_LANGUAGE, generate_html
from book import VOICES, DEFAULT_LANGUAGE, generate_html, refresh
from template import SHELF
# the voices to choose from in the library (Piper and Kokoro), see voices.py
import voices
# an MP3 handed to a phone on the same wifi, see phone.py
import phone

PORT = 8765
LIBRARY = "books"
# where the voice models come from; they weigh 61 MB and are not in the repo
VOICES_URL = "https://huggingface.co/rhasspy/piper-voices/resolve/main"
# errors and suggestions from the library page go here, and from there by mail
# to the author. It is this server that sends them, not the page: no CORS
# between localhost and the site, and no key of any kind in the program
FEEDBACK_URL = "https://mantisbit.com/api/readaloud-feedback"
# one download of a given voice at a time; see ensure_voice()
DOWNLOAD_LOCK = threading.Lock()
# the voice being downloaded right now, for the pages to show: without a
# console there is no other way to see why the first paragraph is slow.
# {"language": ..., "percent": ...} while it lasts, empty otherwise
DOWNLOAD = {}
# where the packaged program (ReadAloud.exe) keeps the books and the voices: the
# user's own data folder, since the program's folder may be read-only and is
# replaced on every update. Run from source, everything stays in the project.
APP_NAME = "ReadAloud"


class UserError(ValueError):
    """A problem the library page shows to the person, in their language.

    The message stays in English (the log, and the fallback); the code and the
    book name go to the page, which has the translations (I18N in template.py,
    keys err_<code>).
    """

    def __init__(self, code, message, name=""):
        super().__init__(message)
        self.code = code
        self.name = name


# The tray menu, in the language of Windows. The pages pick theirs from the
# browser (I18N in template.py); the tray has no browser to ask.
TRAY_TEXT = {
    "en": {"open": "Open library", "quit": "Quit"},
    "de": {"open": "Bibliothek öffnen", "quit": "Beenden"},
    "es": {"open": "Abrir biblioteca", "quit": "Salir"},
}


def system_language():
    """Two-letter code of the Windows display language ("es"), "en" if unknown."""
    try:
        if sys.platform == "win32":
            import ctypes
            import locale

            lcid = ctypes.windll.kernel32.GetUserDefaultUILanguage()
            return (locale.windows_locale.get(lcid) or "en")[:2]
        import locale

        return (locale.getlocale()[0] or "en")[:2].lower()
    except Exception:
        return "en"


def error_body(e):
    """The JSON for a refused request: the English message and, if it has one,
    the code the page translates."""
    return {"error": str(e), "code": getattr(e, "code", None), "name": getattr(e, "name", "")}


# stepping back a paragraph should not cost another synthesis. keyed by the
# language and the text, so it survives moving between pages and books
CACHE = {}
CACHE_LIMIT = 400
# milliseconds of silence for paragraphs with nothing to read out loud
SILENCE_MS = 300
# one voice per language, loaded the first time a book in it is read: the
# library holds books in several languages and a model takes seconds to load
LOADED = {}
# the server answers requests on several threads (so the library page keeps
# refreshing while a book is prepared), but one voice synthesizes one text at a
# time
VOICE_LOCK = threading.Lock()
# books being prepared from the library page: name -> "building" or the error
# that stopped it. a finished book leaves this and shows up in library()
JOBS = {}
# books being turned into one mp3 from the library page: name -> {"done", "total"}
# while it runs, or the error that stopped it. a finished export leaves this:
# the mp3 next to the book's index.html is what /library reports
EXPORTS = {}
# the gap between paragraphs in the mp3, as the reader leaves one between them
PAUSE_MS = 400
# the mp3 is always called this, inside the book's folder like index.html: with
# the book's name it would be there twice, and long titles pass Windows' 260
MP3 = "audio.mp3"
MP3_KBPS = 64


def library():
    """The books already prepared, in alphabetical order.

    A folder counts as a book once it has an index.html, which is the last
    thing generate_html() writes: a run interrupted halfway leaves figures
    behind but no page, and is correctly not offered.
    """
    if not os.path.isdir(LIBRARY):
        return []
    return sorted(
        name
        for name in os.listdir(LIBRARY)
        if os.path.isfile(os.path.join(LIBRARY, name, "index.html"))
    )


def book_url(name):
    """The address a book is read at, percent-encoded like location.pathname.

    It has to match exactly: the reader keys its bookmark by its own path, and
    the library reads that bookmark back with this url.
    """
    return "/%s/%s/index.html" % (LIBRARY, quote(name))


def clean_path(text):
    """Clean up a path that was typed into the terminal or dragged onto it.

    Dragging a file in brings the quotes along with it. And ~ is expanded by
    the shell, but whatever is typed at an input() arrives raw, so expanduser
    has to translate it to the home directory (on Windows, %USERPROFILE%).
    """
    return os.path.expanduser(text.strip().strip('"').strip("'"))


def book_name(filename):
    """The folder a PDF is prepared into: its file name, without the .pdf.

    basename() also drops any directory a browser might send along with the
    name, so an upload can never write outside books/.
    """
    name = os.path.splitext(os.path.basename(filename.replace("\\", "/")))[0]
    name = name.strip()
    if name in ("", ".", ".."):
        raise UserError("no_name", "that file has no usable name")
    return name


def choose_book(arguments):
    """Read the book to open from the arguments.

    Returns (pdf, start, rebuild), with pdf None when there are no arguments:
    then the library is opened in the browser instead.
    """
    rebuild = "-r" in arguments
    arguments = [a for a in arguments if a != "-r"]
    if not arguments:
        return None, 0, rebuild
    pdf = clean_path(arguments[0])
    if not os.path.isfile(pdf):
        sys.exit("cannot find %r" % pdf)
    start = max(0, int(arguments[1]) - 1) if len(arguments) > 1 else 0
    return pdf, start, rebuild


def prepare(pdf, start, rebuild):
    """Leave the book ready under books/<name>/ and return its url.

    Processing is skipped when the page is already there, unless -r was given:
    a book takes minutes to build and is rebuilt only when asked.
    """
    name = book_name(pdf)
    folder = os.path.join(LIBRARY, name)
    out = os.path.join(folder, "index.html")
    if rebuild or not os.path.isfile(out):
        os.makedirs(folder, exist_ok=True)
        print("preparing %s ..." % name)
        blocks, language = generate_html(pdf, out, start, title=name)
        print("  %d blocks, in %s" % (len(blocks), language))
    else:
        print("%s was already prepared (-r to rebuild it)" % name)
    return book_url(name)


def build(pdf, name, start):
    """Prepare a book in the background, for the library page.

    It takes minutes, so it runs on its own thread and reports through JOBS,
    which the page polls. The book appears on the shelf by itself once its
    index.html is written.
    """
    try:
        folder = os.path.join(LIBRARY, name)
        os.makedirs(folder, exist_ok=True)
        print("preparing %s ..." % name)
        blocks, language = generate_html(
            pdf, os.path.join(folder, "index.html"), start, title=name
        )
        print("  %d blocks, in %s" % (len(blocks), language))
        # the voice is fetched now, while the page still says "preparing",
        # rather than on the first paragraph, where the wait has no explanation
        ensure_voice(language)
        JOBS.pop(name, None)
    except Exception as e:
        print("  %s failed: %s" % (name, e))
        JOBS[name] = "failed: %s" % e


# the pages tell the server they are still open (GET /alive, every 15 s) and
# when one closes (POST /bye). With no page left the server stops by itself,
# so closing the browser closes ReadAloud too: a server left running in some
# terminal kept the port, and the next start opened that old one instead
# Each page has an id: it is "open" from its first /alive until its /bye, so
# the server knows when the last one closed and stops a few seconds later,
# instead of waiting a minute for pings that stopped (it looked as if it never
# closed). "seen" is the last word from any page, "empty" since when none is open
PAGES = {"open": set(), "seen": None, "empty": None}
# with no page open, how long before stopping: enough to go from the library
# to a book, where one page closes and the next opens
BYE_GRACE = 4
# with no word from any page for this long, they are gone (the browser was
# killed, say, and never said bye)
SILENCE = 180


def busy():
    """Something that must not be cut off: a book being prepared, an MP3
    being made, a voice downloading, an MP3 on its way to a phone."""
    return (any(j == "building" for j in JOBS.values())
            or any(isinstance(e, dict) for e in EXPORTS.values())
            or bool(DOWNLOAD) or KOKORO_LOCK.locked() or phone.sending())


def watch_pages():
    """Stop the program once no page has been open for a while (see PAGES)."""
    while True:
        time.sleep(1)
        seen = PAGES["seen"]
        if seen is None or busy():
            continue
        now = time.monotonic()
        empty = PAGES["empty"]
        closed = not PAGES["open"] and empty is not None and now - empty > BYE_GRACE
        if closed or now - seen > SILENCE:
            print("no page open any more: closing", flush=True)
            # the whole process, the tray icon of the packaged program with it
            os._exit(0)


def refresh_library():
    """Give every book on the shelf the current reader.

    The reader is copied into each book's index.html when it is prepared, so
    an update of the program (the paragraphs prepared further ahead, say) never
    reached the books people already had. refresh() rebuilds the page around
    the same text and only writes when something changed; a book it cannot
    read keeps its old reader rather than stopping the start.
    """
    for name in library():
        try:
            if refresh(os.path.join(LIBRARY, name, "index.html")):
                print("updated the reader of %s" % name)
        except Exception as e:
            print("could not update the reader of %s: %s" % (name, e))


def check_new(name):
    """Refuse a book the library already has, or is already preparing."""
    if name in library():
        raise UserError("exists", "“%s” is already in the library" % name, name)
    if JOBS.get(name) == "building":
        raise UserError("preparing", "“%s” is already being prepared" % name, name)


def start_build(pdf, name, start):
    """Queue a book from the library page."""
    check_new(name)
    JOBS[name] = "building"
    threading.Thread(target=build, args=(pdf, name, start), daemon=True).start()


def language_of(out):
    """The language detected for the book when it was prepared.

    The html carries it in <html lang>. It has to be stored there because when
    a book is opened off the shelf the PDF need not still be on disk, so the
    text cannot be examined again.

    Falls back to the default voice if the file or the attribute is missing,
    which is what happens with books built before this was stored.
    """
    try:
        with open(out, encoding="utf-8") as f:
            header = f.read(500)
    except OSError:
        return DEFAULT_LANGUAGE
    found = re.search(r'<html lang="([a-z]{2})"', header)
    return found.group(1) if found else DEFAULT_LANGUAGE


def voice_url(model):
    """The URL a Piper model is downloaded from.

    The file name already contains its own path: de_DE-thorsten-medium lives
    under de/de_DE/thorsten/medium, so the URL can be rebuilt from the name
    alone and no table of links has to be maintained.
    """
    locale, name, quality = model[: -len(".onnx")].split("-")
    return "%s/%s/%s/%s/%s/%s" % (
        VOICES_URL, locale.split("_")[0], locale, name, quality, model
    )


def download(url, path):
    """Fetch url into path, printing the progress as it goes.

    It goes to a .part file that is renamed only once complete, so a download
    cut halfway never leaves behind a model that looks fine and fails to load.
    """
    part = path + ".part"
    with urllib.request.urlopen(url, timeout=60) as r, open(part, "wb") as f:
        total = int(r.headers.get("Content-Length") or 0)
        done, shown = 0, -1
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
            if total:
                DOWNLOAD["percent"] = done * 100 // total
            if total and done * 10 // total != shown:
                shown = done * 10 // total
                print("  %3d %%  (%d of %d MB)" % (shown * 10, done >> 20, total >> 20))
    os.replace(part, path)


def ensure_voice(language):
    """Make sure the model for a language is on disk, downloading it if not.

    Returns the model's file name, or None when it is missing and could not be
    fetched (no internet, say). The small .json goes second, and a model counts
    as present only when both are there. The lock stops two books in the same
    language from fetching the same 61 MB at once.
    """
    model = VOICES.get(language, VOICES[DEFAULT_LANGUAGE])
    with DOWNLOAD_LOCK:
        if os.path.isfile(model) and os.path.isfile(model + ".json"):
            return model
        print("downloading the %s voice (%s, about 60 MB, only once) ..." % (language, model))
        DOWNLOAD.update(language=language, percent=0)
        try:
            for name in (model, model + ".json"):
                if not os.path.isfile(name):
                    download(voice_url(model).replace(model, name), name)
        except OSError as e:
            print("  could not download it: %s" % e)
            print("  it can also be fetched by hand:")
            for name in (model, model + ".json"):
                print("    curl -LO %s" % voice_url(model).replace(model, name))
            return None
        finally:
            DOWNLOAD.clear()
        print("  done")
        return model


def load_voice(language):
    """Load the voice for the language of the book, downloading it if needed.

    If it cannot be had, reading carries on with the default voice: German
    read with an English accent is ugly, but it beats having no reader at all.
    main() has already made sure the default is on disk, so there is always
    something to fall back to.
    """
    model = ensure_voice(language)
    if model is None:
        model = VOICES[DEFAULT_LANGUAGE]
        print("reading with %s in the meantime" % model)
    print("loading %s ..." % model)
    return PiperVoice.load(model)


def voice_for(language):
    """The voice for a language, loaded the first time it is asked for."""
    if language not in VOICES:
        language = DEFAULT_LANGUAGE
    if language not in LOADED:
        LOADED[language] = load_voice(language)
    return LOADED[language]


def synthesize(language, text):
    """Return the WAV for this text, ready to send to the browser.

    With the voice chosen for the language in the library (voices.py); Piper's
    goes on as before, Kokoro's goes through voices.pcm()."""
    v = voices.current(language)
    # key = (language, text)
    # by voice, not language: after a change of voice the cache would replay the old one
    key = (v["id"], text)
    if key in CACHE:
        return CACHE[key]
    if v["engine"] == "kokoro":
        with VOICE_LOCK:
            started = time.monotonic()
            samples, rate = voices.pcm(v, text, None)
            # what reading takes here feeds the MP3's time estimate
            voices.learn("kokoro", len(text), time.monotonic() - started)
        if not samples:
            # nothing speakable: the same breath of silence as below
            samples = bytes(2 * rate * SILENCE_MS // 1000)
        memory = io.BytesIO()
        with wave.open(memory, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes(samples)
        data = memory.getvalue()
        if len(CACHE) > CACHE_LIMIT:
            CACHE.clear()
        CACHE[key] = data
        return data
    with VOICE_LOCK:
        voice = voice_for(language)
        memory = io.BytesIO()
        with wave.open(memory, "wb") as w:
            # the format is set by hand because a paragraph with no actual
            # words in it ("• ...") makes piper emit no audio at all; nothing
            # then sets the format and wave raises "# channels not specified"
            # on close
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(voice.config.sample_rate)
            voice.synthesize_wav(text, w, set_wav_format=False)
            if w.getnframes() == 0:
                # an empty wav never plays, so the browser would never fire
                # "ended" and the reader would stall here: a short breath of
                # silence keeps it moving
                w.writeframes(
                    bytes(2 * voice.config.sample_rate * SILENCE_MS // 1000)
                )
    data = memory.getvalue()
    if len(CACHE) > CACHE_LIMIT:
        CACHE.clear()
    CACHE[key] = data
    return data


# the tags that never get a closing tag; counting them would leave the parser
# thinking it is still inside the paragraph
VOID = {"br", "img", "hr", "wbr", "input"}


class Paragraphs(HTMLParser):
    """The text of every element with data-i, in reading order: exactly what
    the reader sends to /tts one by one (its textContent)."""

    def __init__(self):
        super().__init__()
        self.texts = []
        self.depth = 0  # above 0 while inside a data-i element

    def handle_starttag(self, tag, attrs):
        if tag in VOID:
            return
        if self.depth:
            self.depth += 1
        elif any(k == "data-i" for k, _ in attrs):
            self.depth = 1
            self.texts.append("")

    def handle_endtag(self, tag):
        if self.depth and tag not in VOID:
            self.depth -= 1

    def handle_data(self, data):
        if self.depth:
            self.texts[-1] += data


def paragraphs(name):
    """The book's paragraphs, from its own html: the PDF may be long gone."""
    with open(os.path.join(LIBRARY, name, "index.html"), encoding="utf-8") as f:
        parser = Paragraphs()
        parser.feed(f.read())
    # return [t.strip() for t in parser.texts if t.strip()]
    # the browser drops NUL characters while parsing the html (some PDFs carry
    # them), so textContent never has them; piper refuses a text that does
    texts = [t.replace("\x00", "").strip() for t in parser.texts]
    return [t for t in texts if t]


def pcm(voice, text):
    """The raw samples for this text, without the wav header lameenc does not
    want. Not through synthesize(): a whole book would flood CACHE."""
    memory = io.BytesIO()
    with wave.open(memory, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(voice.config.sample_rate)
        voice.synthesize_wav(text, w, set_wav_format=False)
    memory.seek(0)
    with wave.open(memory, "rb") as r:
        return r.readframes(r.getnframes())


def export_voices(name):
    """The two ways an MP3 can be made, with how long each would take here:
    the fast voice (the language's Piper) and the chosen one, when that is a
    different, slower one. {"fast": {...}, "chosen": {...} or None}"""
    language = language_of(os.path.join(LIBRARY, name, "index.html"))
    chars = sum(len(t) for t in paragraphs(name))
    fast, chosen = voices.default(language), voices.current(language)

    def option(v):
        return {"name": v["name"], "seconds": round(voices.seconds_for(v["engine"], chars))}

    return {"fast": option(fast), "chosen": option(chosen) if chosen is not fast else None}


# def export(name):
def export(name, fast=False):
    """Read the whole book into books/<name>/audio.mp3, in the background.

    It is written to .part and renamed at the end, so a half-done mp3 is never
    offered. One paragraph at a time holds VOICE_LOCK, so reading a book while
    another exports still works, just slower.

    fast: with the language's Piper voice, minutes; otherwise with the chosen
    one, which with Kokoro can take half an hour. The progress counts the
    text, not the paragraphs (one long paragraph froze the percentage), and
    says how long is left.
    """
    # out = os.path.join(LIBRARY, name, name + ".mp3")
    out = os.path.join(LIBRARY, name, MP3)
    try:
        texts = paragraphs(name)
        # with VOICE_LOCK:
        #     voice = voice_for(language_of(os.path.join(LIBRARY, name, "index.html")))
        # rate = voice.config.sample_rate
        # with the voice chosen for the book's language, Piper or Kokoro
        language = language_of(os.path.join(LIBRARY, name, "index.html"))
        # v = voices.current(language)
        v = voices.default(language) if fast else voices.current(language)
        with VOICE_LOCK:
            voice = voice_for(language) if v["engine"] == "piper" else None
        rate = voice.config.sample_rate if voice else voices.KOKORO_RATE
        encoder = lameenc.Encoder()
        encoder.set_in_sample_rate(rate)
        encoder.set_channels(1)
        encoder.set_bit_rate(MP3_KBPS)  # it is a voice; 64 kbps is plenty
        encoder.set_quality(2)
        pause = bytes(2 * rate * PAUSE_MS // 1000)
        print("exporting %s to mp3 with %s (%d paragraphs) ..." % (name, v["name"], len(texts)))
        total = sum(len(t) for t in texts) or 1
        # done, worked = 0, 0.0
        # the voice is loaded before the clock starts: counted in the first
        # paragraph, its seconds made the start look far slower than it was
        with VOICE_LOCK:
            voices.pcm(v, "Ok.", voice)
        done = 0
        # characters per second, from what this computer did before, then
        # eased toward each paragraph's: taken raw, one short or long
        # paragraph made the time left jump (10, 5, 1, 2 min)
        pace = voices.speed(v["engine"])
        EXPORTS[name] = {"done": 0, "total": total, "left": round(total / pace)}
        with open(out + ".part", "wb") as f:
            for i, text in enumerate(texts):
                with VOICE_LOCK:
                    # audio = pcm(voice, text)
                    started = time.monotonic()
                    audio = voices.pcm(v, text, voice)[0]
                    took = time.monotonic() - started
                f.write(encoder.encode(audio + pause))
                # EXPORTS[name] = {"done": i + 1, "total": len(texts)}
                done += len(text)
                voices.learn(v["engine"], len(text), took)
                # left = (total - done) * worked / done if done else 0
                if len(text) >= 150 and took > 0:
                    pace = pace * 0.85 + (len(text) / took) * 0.15
                EXPORTS[name] = {"done": done, "total": total, "left": round((total - done) / pace)}
            f.write(encoder.flush())
        os.replace(out + ".part", out)
        EXPORTS.pop(name, None)
        print("  %s.mp3 ready" % name)
    except Exception as e:
        print("  exporting %s failed: %s" % (name, e))
        EXPORTS[name] = "failed: %s" % e


# voices picked in the library whose download failed: id -> the reason, for
# the page to show. Cleared when it is tried again
VOICE_ERRORS = {}
# one Kokoro download at a time. Not DOWNLOAD_LOCK: ensure_voice() takes that
# one even just to see the Piper model is on disk, and with Kokoro's 353 MB
# holding it the book waited for the whole download instead of reading with
# its default voice meanwhile
KOKORO_LOCK = threading.Lock()


def fetch_voice(v):
    """Download a voice picked in the library, in the background.

    Piper goes through ensure_voice() as always. Kokoro's files go into
    kokoro/, each through download() (a .part renamed at the end, the progress
    in DOWNLOAD), so a voice counts as installed only once all of it is there.
    Until then the language keeps reading with its default voice.
    """
    VOICE_ERRORS.pop(v["id"], None)
    if v["engine"] == "piper":
        if ensure_voice(v["language"]) is None:
            VOICE_ERRORS[v["id"]] = "no internet connection"
        return
    # with DOWNLOAD_LOCK:
    with KOKORO_LOCK:
        try:
            os.makedirs(voices.KOKORO_DIR, exist_ok=True)
            for name, url in v["files"]:
                path = voices.kokoro_path(name)
                if os.path.isfile(path):
                    continue
                print("downloading %s (%s) ..." % (name, v["name"]))
                DOWNLOAD.update(language=v["language"], voice=v["name"], percent=0)
                download(url, path)
            print("  %s ready" % v["name"])
        except OSError as e:
            print("  could not download %s: %s" % (v["name"], e))
            VOICE_ERRORS[v["id"]] = str(e)
        finally:
            DOWNLOAD.clear()


class Reader(SimpleHTTPRequestHandler):
    """Serves the library and the book folders, and answers the POSTs.

    The books themselves are plain static files: the html, the figures and the
    javascript are all inherited from SimpleHTTPRequestHandler. On top of that:

        GET  /          the library page
        GET  /library   the books and the ones being prepared, as json
        POST /tts       text in, wav out
        POST /upload    a pdf chosen in the browser, as the raw request body
        POST /add       {"path": ..., "start": ...} for a pdf already on disk
        GET  /voices    the voices of each language and which one is chosen
        GET  /voice-sample/<id>.mp3   a voice's bundled 12 s sample
        POST /voices    {"language": ..., "id": ...} read that language with it
        POST /phone     {"name": ...} its mp3 to a phone: the QR (phone.py)
        GET  /phone     how that is going; POST /phone-stop ends it
    """

    def end_headers(self):
        # A rebuilt book keeps its file names (figures/p048_0.png), so without
        # this the browser kept showing the old figure, sideways, until Ctrl+F5.
        # no-cache = ask every time; the files carry Last-Modified, so an
        # unchanged one costs a 304 and nothing is sent again.
        if self.command == "GET":
            self.send_header("Cache-Control", "no-cache")
        super().end_headers()

    def do_GET(self):
        path = urlsplit(self.path).path
        if path in ("/", "/index.html"):
            # self.reply(200, SHELF.encode("utf-8"), "text/html; charset=utf-8")
            # the page starts in the language of Windows (the browser often
            # says English first); only [a-z] reaches the page
            lang = re.sub(r"[^a-z]", "", system_language())[:2] or "en"
            page = SHELF.replace("@SYSLANG@", lang)
            self.reply(200, page.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/library":
            # newest first: the folded shelf shows only its first row, and
            # that row should be what was added last
            names = sorted(
                library(),
                key=lambda n: os.path.getctime(os.path.join(LIBRARY, n)),
                reverse=True,
            )
            books = [
                {
                    "name": name,
                    "url": book_url(name),
                    "lang": language_of(
                        os.path.join(LIBRARY, name, "index.html")
                    ),
                    # whether the book already has its mp3 next to the index.html
                    # "mp3": os.path.isfile(os.path.join(LIBRARY, name, name + ".mp3")),
                    "mp3": os.path.isfile(os.path.join(LIBRARY, name, MP3)),
                }
                for name in names
            ]
            # and the exports under way, for their progress. A .part with no
            # export behind it is one the program was closed in the middle of:
            # EXPORTS did not survive, so without this the card would say nothing
            exports = dict(EXPORTS)
            for name in names:
                part = os.path.join(LIBRARY, name, MP3 + ".part")
                if name not in exports and os.path.isfile(part):
                    exports[name] = "interrupted"
            # self.json(200, {"books": books, "jobs": JOBS, "download": DOWNLOAD})
            # self.json(200, {"books": books, "jobs": JOBS, "download": DOWNLOAD, "exports": exports})
            # "store": whether "Rate it in the Microsoft Store" makes sense. Any
            # Windows 10/11 opens the ms-windows-store: link; Linux has no Store
            store = sys.platform == "win32"
            self.json(200, {"books": books, "jobs": JOBS, "download": DOWNLOAD,
                            "exports": exports, "store": store})
        elif path == "/favicon.ico":
            # the browser asks for it by itself; the png is what it gets
            try:
                with open(resource("assets", "readaloud.png"), "rb") as f:
                    self.reply(200, f.read(), "image/png")
            except OSError:
                self.send_error(404)
        elif path == "/voices":
            # the voices of each language, which is chosen and installed, and
            # what is downloading, for the library's Voices tab and dialog
            self.json(200, {
                "languages": {lang: voices.public(lang) for lang in voices.CATALOG},
                "chosen": voices.choices(),
                "download": DOWNLOAD,
                "errors": VOICE_ERRORS,
            })
        elif path == "/phone":
            self.json(200, phone.status())
        elif path == "/alive":
            # a page saying it is (still) open, see watch_pages()
            PAGES["seen"] = time.monotonic()
            page = parse_qs(urlsplit(self.path).query).get("id", [""])[0][:40]
            if page:
                PAGES["open"].add(page)
                PAGES["empty"] = None
            self.reply(204, b"", "text/plain")
        elif path == "/export-options":
            # the fast voice and the chosen one, with how long each MP3 would
            # take on this computer; only books on the shelf
            name = parse_qs(urlsplit(self.path).query).get("name", [""])[0]
            if name not in library():
                self.json(400, error_body(UserError("no_book", "there is no such book")))
            else:
                self.json(200, export_voices(name))
        elif path.startswith("/voice-sample/"):
            # the bundled 12 s sample of a voice; only ids from the catalog,
            # never a path
            v = voices.find(path[len("/voice-sample/"):].replace(".mp3", ""))
            try:
                with open(resource("assets", "voices", v["id"] + ".mp3"), "rb") as f:
                    self.reply(200, f.read(), "audio/mpeg")
            except (OSError, TypeError):
                self.send_error(404)
        elif path.endswith(".mp3"):
            self.send_mp3()
        # the optional translation add-on, see translate.py
        elif translate.ENABLED and path == "/translate.js":
            translate.serve_script(self)
        elif translate.ENABLED and translate.serve_book(self, path):
            pass
        else:
            super().do_GET()

    def send_mp3(self):
        """An mp3 from Audios, in pieces when the player asks for them.

        SimpleHTTPRequestHandler always sends the whole file and ignores the
        Range header, and without it the browser does not let the bar be moved.
        Only files inside the library, found the same way as every other file.
        """
        file = self.translate_path(self.path)
        if (not os.path.realpath(file).startswith(os.path.realpath(LIBRARY) + os.sep)
                or not os.path.isfile(file)):
            self.send_error(404)
            return
        size = os.path.getsize(file)
        start, end = 0, size - 1
        # bytes=START-END, bytes=START- (to the end) or bytes=-N (the last N)
        found = re.match(r"bytes=(\d*)-(\d*)$", self.headers.get("Range", ""))
        if found and (found.group(1) or found.group(2)):
            if found.group(1):
                start = int(found.group(1))
                if found.group(2):
                    end = min(int(found.group(2)), size - 1)
            else:
                start = max(0, size - int(found.group(2)))
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            self.send_response(206)
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        else:
            self.send_response(200)
        self.send_header("Content-Type", "audio/mpeg")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        self.end_headers()
        try:
            with open(file, "rb") as f:
                f.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = f.read(min(left, 1 << 16))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except ConnectionError:
            # the player moved on to another piece and closed this one
            pass

    def do_POST(self):
        parts = urlsplit(self.path)
        query = parse_qs(parts.query)
        if parts.path == "/tts":
            self.tts(query.get("lang", [DEFAULT_LANGUAGE])[0])
        elif parts.path == "/upload":
            self.upload(query)
        elif parts.path == "/add":
            self.add()
        elif parts.path == "/delete":
            self.delete()
        elif parts.path == "/export":
            self.export_book()
        elif parts.path == "/delete-mp3":
            self.delete_mp3()
        elif parts.path == "/feedback":
            self.feedback()
        elif parts.path == "/voices":
            self.choose_voice()
        elif parts.path == "/phone":
            self.to_phone()
        elif parts.path == "/phone-stop":
            phone.stop()
            self.json(200, {"ok": True})
        elif parts.path == "/bye":
            # a page closing (sendBeacon on pagehide), see watch_pages()
            PAGES["open"].discard(query.get("id", [""])[0][:40])
            if not PAGES["open"]:
                PAGES["empty"] = time.monotonic()
            self.reply(204, b"", "text/plain")
        elif translate.ENABLED and parts.path == "/translate":
            translate.handle_post(self, query)
        else:
            self.send_error(404)

    def delete(self):
        """Remove a book for good: its folder, with the page, the figures and
        the uploaded pdf. A book that failed to prepare can be removed the same
        way, which also clears it off the shelf."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            name = str(json.loads(self.rfile.read(length) or b"{}").get("name", ""))
            # only names that are actually on the shelf, never a path: this
            # deletes folders, so nothing from the request gets near rmtree
            known = set(library()) | set(JOBS)
            # if name not in known or JOBS.get(name) == "building":
            # nor while it is being exported: rmtree would pull the folder from under the mp3
            if name not in known or JOBS.get(name) == "building" or isinstance(EXPORTS.get(name), dict):
                raise UserError("no_book", "there is no such book to delete")
            shutil.rmtree(os.path.join(LIBRARY, name), ignore_errors=True)
            JOBS.pop(name, None)
            print("deleted %s" % name)
        except ValueError as e:
            self.json(400, error_body(e))
            return
        self.json(200, {"name": name})

    def export_book(self):
        """Start the mp3 of a book on the shelf; the page follows it in /library."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            # name = str(json.loads(self.rfile.read(length) or b"{}").get("name", ""))
            body = self.rfile.read(length)
            name = str(json.loads(body or b"{}").get("name", ""))
            # only names on the shelf, never a path, as in delete()
            if name not in library():
                raise UserError("no_book", "there is no such book")
            if isinstance(EXPORTS.get(name), dict):
                raise UserError("exporting", "“%s” is already being exported" % name, name)
            EXPORTS[name] = {"done": 0, "total": 0}
            # threading.Thread(target=export, args=(name,), daemon=True).start()
            # "fast": with the quick voice instead of the chosen one
            fast = bool(json.loads(body or b"{}").get("fast"))
            threading.Thread(target=export, args=(name, fast), daemon=True).start()
        except ValueError as e:
            self.json(400, error_body(e))
            return
        self.json(200, {"name": name})

    def feedback(self):
        """An error or a suggestion written on the library page, passed on to
        mantisbit.com, which mails it. Besides what the person wrote, only the
        system and the interface language go along: nothing about the books."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            sent = json.loads(self.rfile.read(length) or b"{}")
            body = json.dumps({
                "message": str(sent.get("message", "")),
                "email": str(sent.get("email", "")),
                # the honeypot, checked by the site
                "website": str(sent.get("website", "")),
                "lang": str(sent.get("lang", "")),
                "system": "%s %s" % (platform.system(), platform.release()),
                "packaged": frozen(),
            }).encode("utf-8")
            request = urllib.request.Request(
                FEEDBACK_URL, data=body, method="POST",
                headers={"Content-Type": "application/json", "User-Agent": "ReadAloud"},
            )
            with urllib.request.urlopen(request, timeout=20) as r:
                r.read()
        except urllib.error.HTTPError as e:
            # the site's own answer: invalid, rate_limited or send_failed
            try:
                code = json.loads(e.read()).get("error", "")
            except ValueError:
                code = ""
            self.json(e.code, {"error": "HTTP %d" % e.code, "code": "feedback_" + (code or "send_failed")})
            return
        except (OSError, ValueError) as e:
            # no connection, most likely: the page says so
            self.json(502, {"error": str(e), "code": "feedback_offline"})
            return
        self.json(200, {"ok": True})

    def choose_voice(self):
        """{"language": "de", "id": "victoria"}: read that language with this
        voice from now on, downloading it first if it is not here yet."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            sent = json.loads(self.rfile.read(length) or b"{}")
            v = voices.find(str(sent.get("id", "")))
            if not v or v["language"] != sent.get("language") or not voices.offered(v):
                raise UserError("no_voice", "there is no such voice")
            voices.choose(v["language"], v["id"])
            print("%s now reads with %s" % (v["language"], v["name"]))
            if not voices.installed(v):
                threading.Thread(target=fetch_voice, args=(v,), daemon=True).start()
        except ValueError as e:
            self.json(400, error_body(e))
            return
        self.json(200, {"id": v["id"], "installed": voices.installed(v)})

    def delete_mp3(self):
        """Remove a book's mp3, so it can be made again. Only the mp3 and a
        leftover .part: the book itself stays on the shelf."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            name = str(json.loads(self.rfile.read(length) or b"{}").get("name", ""))
            # only names on the shelf, never a path, as in delete()
            if name not in library():
                raise UserError("no_book", "there is no such book")
            if isinstance(EXPORTS.get(name), dict):
                raise UserError("exporting", "“%s” is already being exported" % name, name)
            for f in (MP3, MP3 + ".part"):
                try:
                    os.remove(os.path.join(LIBRARY, name, f))
                except FileNotFoundError:
                    pass
            # a failure shown on the card goes with it
            EXPORTS.pop(name, None)
            print("deleted the mp3 of %s" % name)
        except ValueError as e:
            self.json(400, error_body(e))
            return
        except OSError as e:
            # Windows refuses while the file is still being sent to the player
            self.json(500, error_body(e))
            return
        self.json(200, {"name": name})

    def to_phone(self):
        """Offer a book's mp3 to a phone on the same wifi, see phone.py."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            name = str(json.loads(self.rfile.read(length) or b"{}").get("name", ""))
            file = os.path.join(LIBRARY, name, MP3)
            # only names on the shelf, never a path, as in delete()
            if name not in library() or not os.path.isfile(file):
                raise UserError("no_book", "there is no such book")
            # the name as the shelf shows it (pretty() in template.py)
            # the mp3 is made at a steady MP3_KBPS, so its size says how long it is
            secs = round(os.path.getsize(file) * 8 / (MP3_KBPS * 1000))
            lang = language_of(os.path.join(LIBRARY, name, "index.html"))
            offer = phone.share(os.path.abspath(file), name.replace("_", " "), lang, secs)
        except ValueError as e:
            self.json(400, error_body(e))
            return
        except OSError as e:
            print("cannot share with a phone: %s" % e)
            self.json(503, error_body(UserError("no_wifi", "this computer is not on a network")))
            return
        self.json(200, offer)

    def tts(self, language):
        length = int(self.headers.get("Content-Length", 0))
        # "replace" rather than raising: the browser always sends utf-8, but if
        # a stray byte does arrive it is better to read the paragraph with one
        # odd symbol in it than to drop the connection without a word
        text = self.rfile.read(length).decode("utf-8", "replace").strip()
        if not text:
            self.send_error(400, "no text")
            return
        try:
            data = synthesize(language, text)
        except Exception as e:  # let the browser display the reason
            self.send_error(500, str(e))
            return
        self.reply(200, data, "audio/wav")

    def upload(self, query):
        """A pdf picked in the browser. It is kept inside the book's folder,
        which is also what makes a later rebuild possible."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            name = book_name(query.get("name", [""])[0])
            start = max(0, int(query.get("start", ["1"])[0]) - 1)
            # checked before reading the body, so a duplicate is refused
            # without writing anything over the book that is there
            check_new(name)
            folder = os.path.join(LIBRARY, name)
            os.makedirs(folder, exist_ok=True)
            pdf = os.path.join(folder, name + ".pdf")
            with open(pdf, "wb") as f:
                left = length
                while left > 0:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    f.write(chunk)
                    left -= len(chunk)
            start_build(pdf, name, start)
        except ValueError as e:
            self.json(400, error_body(e))
            return
        self.json(200, {"name": name})

    def add(self):
        """A pdf already somewhere on this machine, by its path."""
        length = int(self.headers.get("Content-Length", 0))
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
            pdf = clean_path(str(request.get("path", "")))
            if not os.path.isfile(pdf):
                raise UserError("not_found", "cannot find %s" % pdf, pdf)
            if not pdf.lower().endswith(".pdf"):
                raise UserError("not_pdf", "that is not a pdf")
            name = book_name(pdf)
            start_build(pdf, name, max(0, int(request.get("start", 1)) - 1))
        except ValueError as e:
            self.json(400, error_body(e))
            return
        self.json(200, {"name": name})

    def reply(self, code, data, kind):
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def json(self, code, value):
        self.reply(code, json.dumps(value).encode("utf-8"), "application/json")

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    """The HTTP server, refusing a port that is already taken.

    HTTPServer sets SO_REUSEADDR, which on Linux only lets a restart reuse the
    port straight away, but on Windows lets a second program bind a port that
    is already being listened on. A second double click on ReadAloud.exe then
    started a second server instead of noticing the first one. On Windows the
    option is off, so the bind fails and main() just opens the library.
    """

    allow_reuse_address = sys.platform != "win32"


def frozen():
    """Whether this is the packaged ReadAloud.exe rather than python server.py."""
    return getattr(sys, "frozen", False)


def resource(*parts):
    """A file shipped with the program (the icon): inside the bundle when
    packaged, next to this script when run from source."""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, *parts)


def fail(message):
    """Stop with a message. The packaged program has no console to print it
    in, so there it goes in an ordinary Windows message box."""
    print(message)
    if frozen() and sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, APP_NAME, 0x10)
    sys.exit(1)


def tray(server, url):
    """The icon next to the clock, the only visible part of the packaged
    program: it has no window, and this is how it is reopened and closed.

    It runs on the main thread and blocks until Quit; the server runs on its
    own thread meanwhile. Without pystray (from source, say) it just serves.
    """
    # except ImportError: on Linux importing pystray already looks for a
    # display, and with none (or on some desktops) it raises its own error, not
    # ImportError, which used to close the program right at the start
    try:
        import pystray
        from PIL import Image
    except Exception as e:
        print("no tray here (%s); serving without it" % e)
        server.serve_forever()
        return

    def quit_(icon, _item):
        icon.stop()
        server.shutdown()

    threading.Thread(target=server.serve_forever, daemon=True).start()
    words = TRAY_TEXT.get(system_language(), TRAY_TEXT["en"])
    menu = pystray.Menu(
        # default=True: a plain click on the icon opens the library too
        # pystray.MenuItem("Open library", lambda *_: webbrowser.open(url), default=True),
        # pystray.MenuItem("Quit", quit_),
        pystray.MenuItem(words["open"], lambda *_: webbrowser.open(url), default=True),
        pystray.MenuItem(words["quit"], quit_),
    )
    # pystray.Icon(APP_NAME, Image.open(resource("assets", "readaloud.png")), APP_NAME, menu).run()
    try:
        pystray.Icon(APP_NAME, Image.open(resource("assets", "readaloud.png")), APP_NAME, menu).run()
    except Exception as e:
        # some Linux desktops (GNOME without the AppIndicator extension, a
        # Wayland session with no X) have nowhere to put the icon. The reader
        # works the same without it: keep serving until the process is ended
        print("no tray icon here (%s); the library stays at %s" % (e, url))
        threading.Event().wait()


def data_home():
    """Where each system keeps the data of a user's programs.

    Windows %LOCALAPPDATA%, macOS ~/Library/Application Support, Linux
    $XDG_DATA_HOME or ~/.local/share. Before the Linux build it fell back to
    the home folder itself, which left a ReadAloud folder lying in ~.
    """
    if sys.platform == "win32" and os.environ.get("LOCALAPPDATA"):
        return os.environ["LOCALAPPDATA"]
    if sys.platform == "darwin":
        return os.path.expanduser("~/Library/Application Support")
    return os.environ.get("XDG_DATA_HOME") or os.path.expanduser("~/.local/share")


# The question about the desktop shortcut, in the language of Windows, like the
# tray menu. Asked once, the first time the Store version starts.
SHORTCUT_TEXT = {
    "en": "Would you like a ReadAloud shortcut on your desktop?",
    "de": "Möchtest du eine ReadAloud-Verknüpfung auf dem Desktop?",
    "es": "¿Quieres un acceso directo de ReadAloud en el escritorio?",
}
# the Application Id in packaging/msix/AppxManifest.xml
STORE_APP_ID = "ReadAloud"
SHORTCUT_ASKED = "desktop_shortcut_asked"


def package_family():
    """The package family name when running as the installed Store (MSIX) app,
    None otherwise (from source, or the zipped ReadAloud.exe)."""
    if sys.platform != "win32":
        return None
    try:
        import ctypes

        length = ctypes.c_uint32(0)
        kernel32 = ctypes.windll.kernel32
        # 122 = ERROR_INSUFFICIENT_BUFFER: packaged, and now we know the size;
        # 15700 = APPMODEL_ERROR_NO_PACKAGE: not packaged
        if kernel32.GetCurrentPackageFamilyName(ctypes.byref(length), None) != 122:
            return None
        name = ctypes.create_unicode_buffer(length.value)
        if kernel32.GetCurrentPackageFamilyName(ctypes.byref(length), name) != 0:
            return None
        return name.value
    except Exception:
        return None


def offer_desktop_shortcut():
    """Ask once whether to put a ReadAloud shortcut on the desktop, and make it.

    Store apps only get a Start menu entry, never a desktop icon, and people
    looked for one there after installing. The shortcut opens the installed app
    (shell:AppsFolder), not ReadAloud.exe: that folder changes with every Store
    update. Its icon goes in the package's own LocalCache, a real path Explorer
    can read (writes to %LOCALAPPDATA% itself are redirected for packaged apps).
    Whatever goes wrong only ends up in the log: the reader works the same.
    """
    family = package_family()
    if not family or os.path.exists(SHORTCUT_ASKED):
        return
    try:
        import ctypes
        import subprocess

        with open(SHORTCUT_ASKED, "w", encoding="utf-8") as f:
            f.write("asked\n")
        text = SHORTCUT_TEXT.get(system_language(), SHORTCUT_TEXT["en"])
        # 0x4 yes/no, 0x20 question icon, 0x40000 on top of the browser; 6 = yes
        if ctypes.windll.user32.MessageBoxW(None, text, APP_NAME, 0x4 | 0x20 | 0x40000) != 6:
            print("desktop shortcut: no, thanks")
            return
        cache = os.path.join(os.environ["LOCALAPPDATA"], "Packages", family, "LocalCache")
        os.makedirs(cache, exist_ok=True)
        icon = os.path.join(cache, "readaloud.ico")
        from PIL import Image

        Image.open(resource("assets", "readaloud.png")).save(
            icon, sizes=[(16, 16), (32, 32), (48, 48), (256, 256)]
        )
        # PowerShell makes the .lnk (no pywin32 in the bundle) and finds the real
        # desktop, also when it lives in OneDrive. The values go in by
        # environment, so no quoting of paths inside the script
        script = (
            "$d = [Environment]::GetFolderPath('Desktop');"
            "$s = (New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'ReadAloud PDF Library.lnk'));"
            "$s.TargetPath = Join-Path $env:WINDIR 'explorer.exe';"
            "$s.Arguments = $env:RA_TARGET;"
            "$s.IconLocation = $env:RA_ICON;"
            "$s.Save()"
        )
        env = dict(os.environ, RA_TARGET="shell:AppsFolder\\%s!%s" % (family, STORE_APP_ID), RA_ICON=icon)
        result = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            env=env, capture_output=True, text=True, timeout=30,
            creationflags=0x08000000,  # CREATE_NO_WINDOW: no console flashing
        )
        print("desktop shortcut:", "made" if result.returncode == 0 else result.stderr.strip())
    except Exception as e:
        print("desktop shortcut failed (%s)" % e)


def main():
    """Prepare a book or open the library, and serve until stopped."""
    if frozen():
        # everything below (books/, the voices, the static files the server
        # hands out) is relative, so moving into the data folder is enough
        # data = os.path.join(
        #     os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), APP_NAME
        # )
        data = os.path.join(data_home(), APP_NAME)
        os.makedirs(data, exist_ok=True)
        os.chdir(data)
        # no console: what would have been printed goes to a log in the same
        # folder, which is where to look when something goes wrong
        log = open(os.path.join(data, "readaloud.log"), "w", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = log
        print("%s - books and voices are kept in %s" % (APP_NAME, data))
    # the books prepared with an older version get the current reader
    refresh_library()
    pdf, start, rebuild = choose_book(sys.argv[1:])
    path = prepare(pdf, start, rebuild) if pdf else "/"
    url = "http://localhost:%d%s" % (PORT, path)
    try:
        server = Server(("127.0.0.1", PORT), Reader)
    except OSError:
        # the usual cause is the reader already running: a second double
        # click then just opens the library, which is what it was for
        webbrowser.open(url)
        if frozen():
            sys.exit(0)
        fail("port %d is already in use: the reader is probably already open" % PORT)
    print()
    print("   %s" % url)
    print()
    print("(ctrl-c to stop)")
    # on Linux opening the browser is not reliable: xdg-open depends on the
    # .desktop entry of the default browser, and some of them (Mullvad, for
    # one) wrap their Exec in a sh -c that breaks when it is re-split. There
    # the printed URL has to do; on Windows and macOS it simply opens.
    # if sys.platform in ("win32", "darwin"):
    #     webbrowser.open(url)
    # The packaged Linux program (AppImage) has no terminal to print to, so
    # there it tries anyway: if the browser does not come up, the URL is in
    # readaloud.log and the tray's "Open library" tries again.
    if sys.platform in ("win32", "darwin") or frozen():
        try:
            webbrowser.open(url)
        except Exception as e:
            print("could not open the browser (%s): open %s by hand" % (e, url))
    # the default voice is fetched after the library is already open, not
    # before: the first time that is a 60 MB download, and it looked as if the
    # program had not started. The library does not need a voice; the first
    # paragraph read waits for it, since load_voice() goes through the same
    # lock, and the pages show the progress (DOWNLOAD).
    threading.Thread(target=ensure_voice, args=(DEFAULT_LANGUAGE,), daemon=True).start()
    # the first time the Store version starts, ask about a desktop shortcut. On
    # its own thread: the message box waits for an answer, and the library and
    # the tray should not wait with it
    if frozen():
        threading.Thread(target=offer_desktop_shortcut, daemon=True).start()
    translate.warm_up(ensure_voice)
    # closing the last page closes the program
    threading.Thread(target=watch_pages, daemon=True).start()
    try:
        if frozen():
            tray(server, url)
        else:
            server.serve_forever()
    finally:
        # without this the port stays taken and the next run fails to bind
        server.server_close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        # ctrl-c is the normal way to close this, not an error worth dumping a
        # whole traceback on screen for
        print("\nsee you")
        sys.exit(0)
