"""Contract tests for the app-side remote config (config.smali refresh()).

These lock the exact bugs that crashed the app at every launch (2026-12-03):
  1. the base URL string must exist (a rewrite once kept only "?t=" and
     `new URL("?t=1")` threw MalformedURLException OUTSIDE the try block,
     escaping doInBackground -> AsyncTask rethrow -> crash on launch);
  2. the URL constructor must sit INSIDE the try region;
  3. the comment-skip must be a read-loop (the inverted single-skip would
     parse write_endpoint_file's "# generated ... (host:port) ..." comment
     line as the endpoint and corrupt config.IP/port).
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / "Compiled_apk/smali/com/example/reverseshell2/config.smali"


def _body():
    return CONFIG.read_text()


def test_refresh_has_base_url_with_cache_buster():
    text = _body()
    m = re.search(r'const-string\s+v\d+,\s*"([^"]+)"', text[text.index("refresh"):])
    # find the URL const-string specifically
    urls = re.findall(r'const-string\s+v\d+,\s*"(https://[^"]+)"', text)
    assert urls, "config.refresh() lost its base URL (the launch-crash bug)"
    assert "raw.githubusercontent.com" in urls[0]
    assert "/tunnel_config.txt?t=" in urls[0], \
        "URL must keep the ?t= cache buster: %r" % urls[0]


def test_url_constructor_inside_try_region():
    text = _body()
    refresh = text[text.index(".method public static refresh"):]
    i_try = refresh.index(":try_start_0")
    i_ctor = refresh.index("Ljava/net/URL;-><init>")
    i_end = refresh.index(":try_end_0")
    assert i_try < i_ctor < i_end, \
        "URL constructor must be inside the try region " \
        "(MalformedURLException must reach :catch_0, not escape the method)"


def test_comment_skip_is_a_read_loop():
    text = _body()
    assert ":read_again" in text, "comment-skip loop label missing"
    assert "if-nez v1, :read_again" in text, \
        "comment lines must loop back and be skipped, not parsed as endpoint"
    assert ":second_line" not in text, "old inverted single-skip must be gone"


def test_endpoint_file_format_matches_parser_contract():
    # write_endpoint_file: one comment line then exactly host:port
    import utils
    import tempfile, os
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "tunnel_config.txt")
        utils.write_endpoint_file("example.host", "12345", path=p)
        lines = Path(p).read_text().splitlines()
    assert lines[0].startswith("#"), "first line must be a comment"
    assert lines[1] == "example.host:12345", \
        "second line must be exactly host:port for the app parser: %r" % lines[1]
    host, port = lines[1].split(":", 1)
    assert host == "example.host" and port == "12345"


def test_template_file_has_no_colon_comment_risk():
    # the tracked template: parser must fall back to build-time endpoint,
    # i.e. after the fix every line is a comment -> readLine hits null -> done
    template = (ROOT / "tunnel_config.txt").read_text().splitlines()
    data_lines = [l for l in template if l.strip() and not l.lstrip().startswith("#")]
    assert not data_lines, \
        "tracked template must contain only comments (no endpoint override)"
