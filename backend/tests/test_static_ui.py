"""The built UI must be served with MIME types browsers actually execute.

A module script served as text/plain is rejected by every browser, which shows
up as a blank page. Windows' mimetypes database does exactly that for .js, so
these assertions guard a real, observed failure.
"""

from __future__ import annotations

import mimetypes

import pytest


def test_javascript_mime_type_is_pinned() -> None:
    import app.main  # noqa: F401  - import applies the pinned types

    assert mimetypes.guess_type("index-BTJp3G4S.js")[0] == "text/javascript"
    assert mimetypes.guess_type("module.mjs")[0] == "text/javascript"
    assert mimetypes.guess_type("index.css")[0] == "text/css"
    assert mimetypes.guess_type("style.svg")[0] == "image/svg+xml"


@pytest.mark.skipif(
    not (__import__("app.config", fromlist=["REPO_ROOT"]).REPO_ROOT / "frontend" / "dist").is_dir(),
    reason="frontend/dist not built (run npm run build in frontend/)",
)
def test_built_assets_are_served_with_executable_mime_types(tmp_path) -> None:
    import httpx
    from fastapi.testclient import TestClient

    from app.main import create_app
    from app.settings import Settings

    app = create_app(
        Settings(
            deepseek_api_key="",
            nexus_data_dir=tmp_path,
            nexus_allow_no_key=True,
            nexus_disable_paid_calls=True,
        ),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
    )
    with TestClient(app) as client:
        index = client.get("/")
        assert index.status_code == 200
        assert 'id="root"' in index.text

        import re

        assets = re.findall(r'(?:src|href)="(/assets/[^"]+)"', index.text)
        assert assets, "index.html must reference at least one built asset"
        for asset in assets:
            response = client.get(asset)
            assert response.status_code == 200, asset
            ctype = response.headers["content-type"].split(";")[0]
            if asset.endswith(".js"):
                assert ctype in {"text/javascript", "application/javascript"}, (asset, ctype)
            elif asset.endswith(".css"):
                assert ctype == "text/css", (asset, ctype)
