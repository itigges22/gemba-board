from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import docs_links  # noqa: E402


def test_a_link_to_a_missing_file_is_found_and_other_links_pass(tmp_path):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs/guide.md").write_text("A guide.\n")
    (tmp_path / "README.md").write_text(
        "[guide](docs/guide.md#start) [gone](docs/gone.md) [web](https://example.com) [here](#part)\n"
        '<img src="docs/picture.png">\n')
    subprocess.run(["git", "-C", str(tmp_path), "add", "."], check=True)

    assert docs_links.broken_links(tmp_path) == [("README.md", "docs/gone.md"), ("README.md", "docs/picture.png")]


def test_each_link_in_the_documents_of_this_repository_goes_to_a_file():
    assert docs_links.broken_links(Path(__file__).resolve().parents[2]) == []
