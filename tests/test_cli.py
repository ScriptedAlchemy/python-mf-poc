from pathlib import Path

import pytest

from module_federation import cli


@pytest.mark.parametrize("pair", ["catalog", "=manifest.json", "catalog=", " =manifest.json", "catalog= "])
def test_invalid_remote_overrides_report_an_error_before_building(tmp_path, capsys, pair):
    assert cli.main(["build", "--project", str(tmp_path), "--remote", pair]) == 1
    captured = capsys.readouterr()
    assert "federation: --remote expects non-empty NAME=URL" in captured.err
    assert "No such file" not in captured.err
    assert not (tmp_path / "dist").exists()


@pytest.mark.parametrize("port", ["-1", "65536", "not-a-number"])
def test_serve_rejects_invalid_ports_before_building(tmp_path, capsys, port):
    with pytest.raises(SystemExit) as exc:
        cli.main(["serve", "--project", str(tmp_path), "--port", port])
    assert exc.value.code == 2
    assert "port must be an integer from 0 to 65535" in capsys.readouterr().err
    assert not (tmp_path / "dist").exists()


def test_serve_reports_a_bind_error_without_a_traceback(tmp_path, monkeypatch, capsys):
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="catalog"\n')

    def bind_error(*args):
        raise OSError("address already in use")

    # Windows permits duplicate binds when both HTTP servers use SO_REUSEADDR.
    # Exercise the CLI diagnostic without depending on platform socket rules.
    monkeypatch.setattr(cli, "serve", bind_error)
    assert cli.main(["serve", "--project", str(tmp_path), "--port", "8001"]) == 1
    captured = capsys.readouterr()
    assert "federation: address already in use" in captured.err
    assert "Traceback" not in captured.err
    assert (tmp_path / "dist" / "mf-manifest.json").is_file()


def test_serve_closes_the_server_after_a_serving_error(tmp_path, monkeypatch, capsys):
    class Server:
        closed = False

        def serve_forever(self):
            raise OSError("serving failed")

        def server_close(self):
            self.closed = True

    server = Server()
    monkeypatch.setattr(cli, "build_project", lambda *args: Path(tmp_path))
    monkeypatch.setattr(cli, "serve", lambda *args: (server, "http://127.0.0.1:8001/"))
    assert cli.main(["serve", "--project", str(tmp_path), "--port", "0"]) == 1
    assert server.closed
    assert "federation: serving failed" in capsys.readouterr().err
