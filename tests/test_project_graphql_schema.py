"""Validate every API operation against a pinned real GitHub schema offline."""
import gzip
import hashlib
from pathlib import Path
import unittest

from graphql import build_schema, parse, validate
from tools import project_api


class GraphQLSchemaTests(unittest.TestCase):
    def test_all_documents_validate_against_pinned_github_schema(self):
        path = Path(__file__).parent / "fixtures/github-graphql/schema.graphql.gz"
        data = gzip.decompress(path.read_bytes())
        self.assertEqual(hashlib.sha256(data).hexdigest(),
                         "50f341397d0141b476032a7d33f932a20f51cb65bdd3524e0f5b775a9d5b2bc7")
        schema = build_schema(data.decode("utf-8"))
        operations = {name: value for name, value in vars(project_api).items()
                      if name.endswith("_QUERY")}
        self.assertEqual(set(operations), {
            "PROJECT_QUERY", "FIELDS_QUERY", "CONTENT_QUERY", "CONTENT_ITEMS_QUERY",
            "ITEMS_QUERY", "ITEM_QUERY", "ADD_QUERY", "UPDATE_QUERY", "CLEAR_QUERY",
            "REGISTRATION_HISTORY_QUERY",
        })
        for name, document in operations.items():
            with self.subTest(name=name):
                errors = validate(schema, parse(document))
                self.assertEqual([e.message for e in errors], [])
