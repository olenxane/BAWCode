# 结构化错误回喂：嵌套 schema 校验路径、未知工具提示、错误文本截断
import unittest

from core import register


@register.register(
    name="test_ask",
    description="test tool",
    schema={
        "type": "object",
        "properties": {
            "question": {"type": "string"},
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "title": {"type": "string"},
                        "weight": {"type": "integer"},
                    },
                    "required": ["title"],
                },
            },
            "mode": {"type": "string", "enum": ["fast", "slow"]},
            "timeout": {"type": "integer"},
        },
        "required": ["question", "options"],
    },
    owner="test",
)
def _test_ask(question, options, mode="fast", timeout=0):
    return "ok"


class ArgValidationTest(unittest.TestCase):
    @classmethod
    def tearDownClass(cls):
        register.unregister_owner("test")

    def test_nested_path_errors(self):
        sanitized = register.sanitize_args(
            "test_ask",
            {
                "question": "q",
                "options": [{"title": "a"}, {"weight": "heavy"}],
                "mode": "medium",
            },
        )
        errors = sanitized["errors"]
        self.assertTrue(any(e.startswith("options[1].title") for e in errors), errors)
        self.assertTrue(any(e.startswith("options[1].weight") for e in errors), errors)
        self.assertTrue(any(e.startswith("mode:") and "枚举" in e for e in errors), errors)
        message = register.arg_error_message("test_ask", sanitized)
        self.assertIn("options[1].title", message)

    def test_coercible_scalars_not_rejected(self):
        # 现有 handler 普遍 int() 强转：数字字符串不应被校验误杀
        sanitized = register.sanitize_args(
            "test_ask",
            {"question": "q", "options": [{"title": "a", "weight": "3"}], "timeout": "30"},
        )
        self.assertEqual(sanitized["errors"], [])
        self.assertEqual(sanitized["missing"], [])

    def test_structural_mismatch_rejected(self):
        sanitized = register.sanitize_args(
            "test_ask", {"question": "q", "options": "not-a-list"}
        )
        self.assertTrue(any(e.startswith("options:") for e in sanitized["errors"]))

    def test_error_count_capped(self):
        sanitized = register.sanitize_args(
            "test_ask",
            {"question": "q", "options": [{"weight": "x"}] * 30},
        )
        self.assertLessEqual(len(sanitized["errors"]), register.MAX_ARG_ERRORS)

    def test_unknown_tool_suggests_close_match(self):
        message = register.unknown_tool_message("test_askk")
        self.assertIn("工具不存在: test_askk", message)
        self.assertIn("test_ask", message)
        self.assertIn("tool_search", message)

    def test_truncate_error_text_keeps_head_and_tail(self):
        text = "HEAD" + "x" * 20000 + "TAIL"
        out = register.truncate_error_text(text, cap=1000)
        self.assertLessEqual(len(out), 1100)
        self.assertTrue(out.startswith("HEAD"))
        self.assertTrue(out.endswith("TAIL"))
        self.assertIn("省略中间", out)
        self.assertEqual(register.truncate_error_text("short"), "short")


if __name__ == "__main__":
    unittest.main()
