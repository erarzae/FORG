from app.main import root


def test_root() -> None:
    assert root() == {"ok": True}
