import pytest

from base.packages.docs.frontmatter import FrontmatterError, parse_frontmatter


def test_parses_fields_and_body():
    fields, body = parse_frontmatter("---\nname: x\ndescription: hi there\n---\nthe body\n")
    assert fields == {"name": "x", "description": "hi there"}
    assert body == "the body\n"


def test_unquoted_colon_in_value_raises():
    with pytest.raises(FrontmatterError, match="invalid YAML"):
        parse_frontmatter("---\nargument-hint: e.g. foo: bar\n---\nb")


def test_unterminated_raises():
    with pytest.raises(FrontmatterError, match="not closed"):
        parse_frontmatter("---\nname: x\n")


def test_crlf_line_endings():
    fields, body = parse_frontmatter("---\r\nname: x\r\ndescription: y\r\n---\r\n\r\nbody\r\n")
    assert fields == {"name": "x", "description": "y"}
    assert body == "\nbody\n"
