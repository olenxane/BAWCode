# execute_approved_tool 集成：未知工具、嵌套校验拦截、长异常截断均不中断 loop
import threading
import unittest

from core import register
from core.llm import LLM


@register.register(
    name="test_boom",
    description="always raises",
    schema={
        "type": "object",
        "properties": {"items": {"type": "array", "items": {"type": "object",
                        "properties": {"id": {"type": "string"}}, "required": ["id"]}}},
        "required": ["items"],
    },
    owner="test-exec",
)
def _test_boom(items):
    raise RuntimeError("HEAD" + "x" * 30000 + "TAIL")


def _llm():
    llm = object.__new__(LLM)
    llm._cancel = threading.Event()
    return llm


class ExecuteToolErrorsTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        register.unregister_owner("test-exec")

    def test_unknown_tool_feedback(self):
        result = _llm().execute_approved_tool(
            {"id": "c1", "name": "test_boomm", "arguments": {}}
        )
        self.assertEqual(result["outcome"], "tool_not_found")
        self.assertIn("test_boom", result["content"])
        self.assertIn("tool_search", result["content"])

    def test_nested_validation_blocks_handler(self):
        result = _llm().execute_approved_tool(
            {"id": "c2", "name": "test_boom", "arguments": {"items": [{}]}}
        )
        self.assertEqual(result["outcome"], "invalid_arguments")
        self.assertIn("items[0].id", result["content"])

    def test_long_handler_exception_truncated(self):
        result = _llm().execute_approved_tool(
            {"id": "c3", "name": "test_boom", "arguments": {"items": [{"id": "a"}]}}
        )
        self.assertEqual(result["outcome"], "execution_error")
        self.assertLess(len(result["content"]), 11000)
        self.assertIn("HEAD", result["content"])
        self.assertIn("TAIL", result["content"])


if __name__ == "__main__":
    unittest.main()
