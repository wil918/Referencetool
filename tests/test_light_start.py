"""A light start (app.py --light, used when the personal dashboard launches this app):
everything is served, but the capture queue only resumes once a page is opened."""
import app
import capture


def _count_resumes(monkeypatch):
    calls = []
    monkeypatch.setattr(capture, "resume_pending", lambda: (calls.append(1), (0, 0))[1])
    monkeypatch.setattr(capture, "ensure_worker", lambda: None)
    return calls


def test_light_bootstrap_defers_the_capture_queue(archive, monkeypatch):
    calls = _count_resumes(monkeypatch)
    monkeypatch.setattr(app, "_deferred_wake", False)
    app.bootstrap(light=True)
    assert calls == []
    assert app._deferred_wake is True


def test_dashboard_reads_do_not_wake_but_opening_a_page_does_once(client, monkeypatch):
    calls = _count_resumes(monkeypatch)
    monkeypatch.setattr(app, "_deferred_wake", True)

    # What the dashboard reads: served in full, and the app stays light.
    assert client.get("/api/projects").status_code == 200
    assert client.get("/api/references").status_code == 200
    assert calls == []

    # The user opens the app itself.
    client.get("/index.html")
    assert calls == [1]
    client.get("/")
    assert calls == [1]


def test_a_full_start_resumes_straight_away(archive, monkeypatch):
    calls = _count_resumes(monkeypatch)
    monkeypatch.setattr(app, "_deferred_wake", False)
    app.bootstrap()
    assert calls == [1]
    assert app._deferred_wake is False


def test_no_module_imports_clip_or_chroma_at_the_top():
    # A light start relies on this: torch (via sentence_transformers) and chromadb
    # cost seconds and hundreds of MB to import, so they are imported where used.
    # Read the source rather than sys.modules, which other tests may have filled.
    import ast
    from pathlib import Path

    heavy = {"sentence_transformers", "chromadb", "torch"}
    for path in Path(app.__file__).parent.glob("*.py"):
        for node in ast.parse(path.read_text()).body:
            names = []
            if isinstance(node, ast.Import):
                names = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module.split(".")[0]]
            assert not heavy & set(names), f"{path.name} imports {heavy & set(names)} at module level"
