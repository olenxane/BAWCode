# SpinGuard 重复调用早期提醒：阈值、豁免、预算与空转终止判据不变
import unittest

from core.tools import SpinGuard


def _call(name="read", **args):
    return {"name": name, "arguments": args}


def _result(name="read", content="same"):
    return {"tool_name": name, "content": content}


class RepeatReminderTest(unittest.TestCase):
    def test_streak_reminds_at_third_identical_call(self):
        spin = SpinGuard(12)
        call = _call(file_path="/tmp/a.py")
        self.assertEqual(spin.feed([_result(content="r1")], [call]), [])
        self.assertEqual(spin.feed([_result(content="r2")], [call]), [])
        reminders = spin.feed([_result(content="r3")], [call])
        self.assertTrue(any("连续以相同参数调用 3 次" in r for r in reminders))
        # 第四次不重复提醒同一 streak
        reminders = spin.feed([_result(content="r4")], [call])
        self.assertFalse(any("连续以相同参数" in r for r in reminders))

    def test_same_input_same_result_reminds_at_second(self):
        spin = SpinGuard(12)
        call = _call(name="search", pattern="foo")
        self.assertEqual(spin.feed([_result("search", "hit")], [call]), [])
        # 中间插入别的调用打断 streak，只剩同输入同结果判据
        spin.feed([_result("glob", "g")], [_call(name="glob", pattern="*.py")])
        reminders = spin.feed([_result("search", "hit")], [call])
        self.assertTrue(any("相同结果 2 次" in r for r in reminders))

    def test_description_not_part_of_fingerprint(self):
        spin = SpinGuard(12)
        for i in range(3):
            reminders = spin.feed(
                [_result(content=f"r{i}")],
                [_call(file_path="/tmp/a.py", description=f"第{i}次")],
            )
        self.assertTrue(any("连续以相同参数" in r for r in reminders))

    def test_poll_tools_exempt(self):
        spin = SpinGuard(12)
        call = _call(name="wait_subagent", id="1")
        for _ in range(4):
            reminders = spin.feed([_result("wait_subagent", "running")], [call])
            self.assertEqual(reminders, [])

    def test_reminder_budget_capped(self):
        spin = SpinGuard(12)
        total = 0
        for n in range(6):
            call = _call(name="search", pattern=f"p{n}")
            spin.feed([_result("search", f"hit{n}")], [call])
            spin.feed([_result("glob", f"g{n}")], [_call(name="glob", pattern=f"*.{n}")])
            total += len(spin.feed([_result("search", f"hit{n}")], [call]))
        self.assertLessEqual(total, SpinGuard.REMIND_BUDGET)

    def test_feed_without_calls_keeps_legacy_behavior(self):
        spin = SpinGuard(2)
        self.assertEqual(spin.feed([_result()]), [])
        self.assertFalse(spin.spun_out())
        self.assertEqual(spin.feed([_result()]), [])  # 首次重复：计数 1
        self.assertFalse(spin.spun_out())
        self.assertEqual(spin.feed([_result()]), [])  # 再次重复：计数 2 满
        self.assertTrue(spin.spun_out())  # 空转计数判据不变

    def test_different_args_no_reminder(self):
        spin = SpinGuard(12)
        for i in range(4):
            reminders = spin.feed(
                [_result(content=f"r{i}")], [_call(file_path=f"/tmp/{i}.py")]
            )
            self.assertEqual(reminders, [])


if __name__ == "__main__":
    unittest.main()
