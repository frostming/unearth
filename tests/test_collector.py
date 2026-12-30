import json

import pytest

from unearth import PackageFinder
from unearth.collector import collect_links_from_location
from unearth.link import Link


def test_package_in_directory_with_at_sign(pypi, pypi_session):
    @pypi.route("/simple/path-demo/")
    def index():
        return (
            '<a href="/files/user@example/path_demo-1.0-py3-none-any.whl">1.0</a>',
            200,
            {"Content-Type": "text/html"},
        )

    finder = PackageFinder(
        session=pypi_session, index_urls=["https://test.pypi.org/simple/"]
    )
    best = finder.find_best_match("path-demo").best
    assert best is not None
    assert best.version == "1.0"
    assert best.link.is_wheel


def test_collector_skip_insecure_hosts(pypi_session, caplog):
    collected = list(
        collect_links_from_location(
            pypi_session, Link("http://insecure.com/simple/click")
        )
    )
    assert not collected
    assert "not being trusted" in caplog.records[0].message


def test_collector_skip_vcs_link(pypi_session, caplog):
    collected = list(
        collect_links_from_location(
            pypi_session, Link("git+https://github.com/pallets/click.git")
        )
    )
    assert not collected
    assert "It is a VCS link" in caplog.records[0].message


def test_collect_links_from_404_page(pypi_session):
    link = Link("https://test.pypi.org/simple/not-found")
    collected = list(collect_links_from_location(pypi_session, link))
    assert collected == [link]


def test_skip_non_html_archive(pypi_session, caplog):
    link = Link("https://test.pypi.org/files/click-8.1.3-py3-none-any.whl")
    collected = list(collect_links_from_location(pypi_session, link))
    assert collected == [link]
    assert "Content-Type unsupported" in caplog.records[0].message


@pytest.mark.usefixtures("content_type")
def test_collect_links_from_index_page(pypi_session):
    collected = sorted(
        collect_links_from_location(
            pypi_session, Link("https://test.pypi.org/simple/click")
        ),
        key=lambda link: link.filename,
    )
    assert len(collected) == 5
    assert all(link.url.startswith("https://test.pypi.org") for link in collected)


@pytest.mark.parametrize("filename", ["findlinks", "findlinks/index.html"])
def test_collect_links_from_local_file(pypi_session, fixtures_dir, filename):
    link = Link.from_path(fixtures_dir / filename)
    collected = sorted(
        collect_links_from_location(pypi_session, link),
        key=lambda link: link.filename,
    )
    assert [link.filename for link in collected] == [
        "click-8.1.3-py3-none-any.whl",
        "click-8.1.3.tar.gz",
        "first-2.0.3-py2.py3-none-any.whl",
        "first-2.0.3.tar.gz",
    ]


def test_collect_links_from_local_dir_expand(pypi_session, fixtures_dir):
    link = Link.from_path(fixtures_dir / "findlinks")
    collected = sorted(
        collect_links_from_location(pypi_session, link, expand=True),
        key=lambda link: link.filename,
    )
    assert [link.filename for link in collected] == [
        "Jinja2-3.1.2-py3-none-any.whl",
        "click-8.1.3-py3-none-any.whl",
        "click-8.1.3.tar.gz",
        "first-2.0.3-py2.py3-none-any.whl",
        "first-2.0.3.tar.gz",
    ]


@pytest.mark.parametrize(
    "fields, expected",
    [
        pytest.param({"dist-info-metadata": True}, True, id="legacy-true"),
        pytest.param(
            {"dist-info-metadata": {"sha256": "a" * 64}},
            {"sha256": "a" * 64},
            id="legacy-hash",
        ),
        pytest.param({"dist-info-metadata": False}, False, id="legacy-false"),
        pytest.param({"core-metadata": True}, True, id="core-true"),
        pytest.param(
            {"core-metadata": {"sha256": "b" * 64}},
            {"sha256": "b" * 64},
            id="core-hash",
        ),
        pytest.param({"core-metadata": False}, False, id="core-false"),
        pytest.param({"data-dist-info-metadata": True}, True, id="historical-true"),
        pytest.param(
            {"data-dist-info-metadata": {"sha256": "c" * 64}},
            {"sha256": "c" * 64},
            id="historical-hash",
        ),
        pytest.param({}, None, id="absent"),
        pytest.param(
            {
                "core-metadata": False,
                "dist-info-metadata": True,
                "data-dist-info-metadata": True,
            },
            False,
            id="core-false-precedence",
        ),
        pytest.param(
            {
                "core-metadata": {"sha256": "a" * 64},
                "dist-info-metadata": {"sha256": "b" * 64},
                "data-dist-info-metadata": {"sha256": "c" * 64},
            },
            {"sha256": "a" * 64},
            id="core-hash-precedence",
        ),
        pytest.param(
            {"dist-info-metadata": False, "data-dist-info-metadata": True},
            False,
            id="legacy-false-precedence",
        ),
        pytest.param(
            {
                "dist-info-metadata": {"sha256": "a" * 64},
                "data-dist-info-metadata": {"sha256": "b" * 64},
            },
            {"sha256": "a" * 64},
            id="legacy-hash-precedence",
        ),
    ],
)
def test_json_metadata_fields(pypi, pypi_session, fields, expected):
    @pypi.route("/simple/demo/")
    def index():
        return json.dumps(
            {
                "meta": {"api-version": "1.0"},
                "name": "demo",
                "files": [
                    {
                        "filename": "demo-1.0-py3-none-any.whl",
                        "url": "/files/demo-1.0-py3-none-any.whl",
                        "hashes": {},
                        **fields,
                    }
                ],
            }
        ), {"Content-Type": "application/vnd.pypi.simple.v1+json"}

    finder = PackageFinder(
        session=pypi_session, index_urls=["https://test.pypi.org/simple/"]
    )
    package = finder.find_best_match("demo").best
    assert package is not None
    assert package.link.dist_info_metadata == expected
    expected_url = (
        "https://test.pypi.org/files/demo-1.0-py3-none-any.whl.metadata"
        if expected
        else None
    )
    assert package.as_json()["link"]["metadata"] == expected_url
