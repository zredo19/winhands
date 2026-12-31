"""What the MCP registry checks when a release is published: a mismatch would only show up after PyPI has the version."""
import json, pathlib, re, tomllib

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
README = (ROOT / "README.md").read_text(encoding="utf-8")


def test_server_json_names_the_version_being_released():
    package, = SERVER["packages"]
    assert SERVER["version"] == package["version"] == PROJECT["version"]
    assert package["identifier"] == PROJECT["name"]


def test_readme_proves_to_the_registry_that_the_package_is_ours():
    assert re.search(rf"^<!-- mcp-name: {re.escape(SERVER['name'])} -->$", README, re.M)


def test_registry_description_fits_its_limit():
    assert len(SERVER["description"]) <= 100


def test_readme_links_work_on_pypi_too():
    """PyPI shows this README but not the files next to it: a relative link or image is broken there."""
    links = re.findall(r"\]\(([^)\s]+)\)", README)
    assert [x for x in links if not x.startswith(("https://", "#"))] == []
