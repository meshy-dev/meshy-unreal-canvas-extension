"""The plugin's calls against a saved copy of the hosted MCP's tools/list (tests/fixtures/hosted-tools.json).

Refresh the copy with: python publishing/check_mcp_contract.py --live --save tests/fixtures/hosted-tools.json
"""
import copy
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "publishing"))

from check_mcp_contract import check, validate  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "hosted-tools.json"


def load_tools():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def tool(tools, name):
    return next(t for t in tools if t["name"] == name)


class ContractTests(unittest.TestCase):
    def test_every_call_fits_the_saved_tools_list(self):
        errors, _, stats = check(load_tools())
        self.assertEqual(errors, [])
        self.assertGreater(stats["distinct"], 100)
        self.assertIn("rig_model", stats["tools"])

    def test_a_changed_server_schema_is_caught(self):
        tools = copy.deepcopy(load_tools())
        image = tool(tools, "image_to_3d")["inputSchema"]["properties"]["ai_model"]
        image["enum"] = [v for v in image["enum"] if v != "meshy-t2"]
        tool(tools, "remesh_model")["inputSchema"]["required"].append("new_required_field")
        tool(tools, "download_model")["outputSchema"]["properties"].pop("url")
        tools = [t for t in tools if t["name"] != "rig_model"]
        errors, _, _ = check(tools)
        text = "\n".join(errors)
        self.assertIn("image_to_3d.ai_model: 'meshy-t2' is not one of", text)
        self.assertIn("missing required 'new_required_field'", text)
        self.assertIn("download_model: the answer no longer has ['url']", text)
        self.assertIn("rig_model: no longer offered", text)

    def test_a_new_tool_is_a_notice(self):
        tools = load_tools() + [{"name": "brand_new_tool", "inputSchema": {"type": "object", "properties": {}}}]
        errors, notices, _ = check(tools)
        self.assertEqual(errors, [])
        self.assertIn("brand_new_tool: a tool the server offers that the plugin never calls", notices)
        self.assertNotIn("get_balance: a tool the server offers that the plugin never calls", notices)

    def test_validate_subset(self):
        schema = {"type": "object", "required": ["a"], "additionalProperties": False,
                  "properties": {"a": {"type": ["null", "integer"], "minimum": 100},
                                 "b": {"type": "array", "items": {"type": "string"}, "maxItems": 1}}}
        self.assertEqual(validate({"a": None}, schema, "x"), [])
        self.assertEqual(len(validate({"a": 5, "b": ["p", "q"], "c": 1}, schema, "x")), 3)


if __name__ == "__main__":
    unittest.main()
