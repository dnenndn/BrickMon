"""Behind a proxy (https://brickmon...) an old app.js must never stay in a cache after an update."""
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'app'))
from web.server import create_root_app  # noqa: E402


def client():
    return create_root_app([], plant_cfg={}).test_client()


def test_page_links_versioned_scripts_and_is_not_cached():
    r = client().get('/')
    html = r.get_data(as_text=True)
    assert re.search(r'/static/app\.js\?v=\w+', html) and re.search(r'/static/style\.css\?v=\w+', html)
    assert 'no-cache' in r.headers.get('Cache-Control', '')


def test_version_changes_when_app_js_changes(tmp_path, monkeypatch):
    from web import server
    v1 = server.asset_version()
    js = ROOT / 'app' / 'web' / 'static' / 'app.js'
    st = js.stat()
    import os
    os.utime(js, (st.st_atime, st.st_mtime + 5))
    try:
        assert server.asset_version() != v1
    finally:
        os.utime(js, (st.st_atime, st.st_mtime))


def test_api_answers_are_not_cached():
    r = client().get('/api/i18n')
    assert 'no-store' in r.headers.get('Cache-Control', '')
