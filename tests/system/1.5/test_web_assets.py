"""The web UI bundle has a content hash in its file names, so a browser loads the new bundle after an update instead
of a cached old one (the page refers to the new names)."""
import re

import requests

from moliortest import MOLIOR_URL


def test_index_refers_to_hashed_bundle():
    r = requests.get(f"{MOLIOR_URL}/", timeout=30)
    assert r.status_code == 200, r.text
    scripts = re.findall(r'<script[^>]* src="([^"]+)"', r.text)
    styles = re.findall(r'<link rel="stylesheet" href="([^"]+)"', r.text)
    assert scripts and styles, r.text
    for path in scripts + styles:
        assert re.fullmatch(r"assets/main\.[0-9a-f]{8,}\.(js|css)", path), path
        asset = requests.get(f"{MOLIOR_URL}/{path}", timeout=30)
        assert asset.status_code == 200, path
        assert len(asset.content) > 1000, path
