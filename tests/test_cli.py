import json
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


@pytest.mark.parametrize("interval", ["0", "-1", "nan", "inf"])
@pytest.mark.parametrize("command", ["dev", "types"])
def test_watch_commands_validate_intervals_before_building(tmp_path, capsys, interval, command):
    with pytest.raises(SystemExit) as exc:
        cli.main([command, "--project", str(tmp_path), "--interval", interval])
    assert exc.value.code == 2
    assert "finite positive" in capsys.readouterr().err
    assert not (tmp_path / "dist").exists()


def test_types_rejects_remote_polling_without_watch(tmp_path, capsys):
    assert cli.main(["types", "--project", str(tmp_path), "--poll-remote", "2"]) == 1
    assert "--poll-remote requires --watch" in capsys.readouterr().err


def test_dev_requires_consumer_for_facade(tmp_path, capsys):
    assert cli.main(["dev", "--project", str(tmp_path), "--facade", "host_remotes"]) == 1
    assert "requires at least one --consumer" in capsys.readouterr().err


def test_types_watch_exits_cleanly_on_keyboard_interrupt(tmp_path, monkeypatch, capsys):
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n')

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "watch_loop", interrupt)
    assert cli.main(["types", "--project", str(tmp_path), "--watch"]) == 0
    assert "wrote" in capsys.readouterr().out


def test_inspect_reports_registrations_without_fetching_entries(tmp_path, monkeypatch, capsys):
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\ncatalog="missing/mf-manifest.json"\n'
    )
    instances = []
    original = cli.create_instance

    def create(*args):
        instance = original(*args)
        instances.append(instance)
        return instance

    monkeypatch.setattr(cli, "create_instance", create)
    assert cli.main(["inspect", "--project", str(tmp_path)]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["remotes"][0]["status"] == "registered"
    assert instances[0].options.remotes == []
    assert instances[0].module_cache == {}


def test_explain_cli_reports_a_nonexecuting_default_policy_preview(tmp_path, capsys):
    (tmp_path / "pyproject.toml").write_text('[tool.federation]\nname="host"\n')
    assert cli.main(["explain", "example_package", "--project", str(tmp_path), "--any-version", "--singleton"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["status"] == "unavailable"
    assert document["required_version"] is False and document["singleton"] is True
    assert document["mode"] == "default_policy_preview" and not document["discovery_performed"]


def test_inspect_explicit_load_reports_release_and_closes_the_container(tmp_path, monkeypatch, capsys):
    from module_federation.build import build_project

    provider = tmp_path / "provider"
    provider.mkdir()
    (provider / "pyproject.toml").write_text('[tool.federation]\nname="catalog"\n')
    entry = build_project(provider) / "mf-manifest.json"
    (tmp_path / "pyproject.toml").write_text(
        '[tool.federation]\nname="host"\n[tool.federation.remotes]\n' + f"catalog={json.dumps(str(entry))}\n"
    )
    instances = []
    original = cli.create_instance

    def create(*args):
        instance = original(*args)
        instances.append(instance)
        return instance

    monkeypatch.setattr(cli, "create_instance", create)
    assert cli.main(["inspect", "--project", str(tmp_path), "--load"]) == 0
    document = json.loads(capsys.readouterr().out)
    assert document["remotes"][0]["status"] == "initialized"
    assert len(document["remotes"][0]["release_id"]) == 64
    assert instances[0].options.remotes == [] and instances[0].module_cache == {}
