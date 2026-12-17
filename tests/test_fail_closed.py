# -*- coding: utf-8 -*-
"""审计假通过与安全门洞的回归测试。

上一轮审计用具体输入证明了这些洞存在。这里把每个输入钉死：
假通过必须变成 failed 或 incomplete，越界问题不能拿到带出处的错词条。
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import daniels as d
from daniels.__main__ import main


def run(*argv: str) -> tuple:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


def good_weeks() -> tuple:
    return tuple(
        d.WeekEntry(
            week=i,
            weekly_km=30.0,
            sessions=(d.Session("L", 9.0),),
        )
        for i in (1, 2)
    )


class TestAuditCannotFalselyPass(unittest.TestCase):
    def test_oversized_session_in_race_week_is_not_hidden(self) -> None:
        """比赛周里 ≥ 比赛距离的课不能整条当成比赛排掉。"""
        weeks = list(good_weeks())
        weeks[-1] = d.WeekEntry(
            week=2,
            weekly_km=30.0,
            sessions=(d.Session("L", 20.0), d.Session("L", 10.0)),
            race_km=10.0,
        )
        result = d.audit_plan(
            tuple(weeks), 4, base_source="user", vdot=51.0
        )
        self.assertFalse(result.passed)
        cap_messages = [
            item.message for item in result.findings if item.check == "cap"
        ]
        self.assertTrue(
            any("20.0 km" in message for message in cap_messages),
            result.report(),
        )
        self.assertIn("不参与上限判断", " ".join(result.notes))

    def test_no_paces_means_incomplete_not_passed(self) -> None:
        result = d.audit_plan(good_weeks(), 4, base_source="user")
        self.assertEqual(result.status, "incomplete")
        self.assertFalse(result.passed)
        self.assertFalse(result.complete)
        self.assertTrue(result.unchecked)
        self.assertNotIn("类检查全过", result.summary())
        self.assertNotIn("通过：", result.report())

    def test_vdot_activates_the_minute_limits(self) -> None:
        """周跑量 80 km 的 19 km 长跑，VDOT 20 时约 194 分钟，必须被拦。"""
        weeks = tuple(
            d.WeekEntry(
                week=i, weekly_km=80.0, sessions=(d.Session("L", 19.0),)
            )
            for i in (1, 2)
        )
        result = d.audit_plan(weeks, 4, base_source="user", vdot=20.0)
        self.assertEqual(result.status, "failed")
        self.assertFalse(result.passed)
        self.assertTrue(
            any("分钟" in item.message for item in result.errors),
            result.report(),
        )

    def test_default_base_source_is_assumed(self) -> None:
        result = d.audit_plan(good_weeks(), 4, vdot=51.0)
        self.assertFalse(result.passed)
        self.assertIn("base", [item.check for item in result.warnings])

    def test_unknown_top_level_field_is_rejected(self) -> None:
        payload = {
            "sessions_per_week": 4,
            "base_source": "user",
            "vdot": 51.0,
            "paces": "ignored-before",
            "weeks": [
                {"week": 1, "weekly_km": 30, "sessions": [["L", 9]]},
                {"week": 2, "weekly_km": 30, "sessions": [["L", 9]]},
            ],
        }
        with self.assertRaises(ValueError) as ctx:
            d.plan_from_dict(payload)
        self.assertIn("paces", str(ctx.exception))


class TestPlanFromDictContract(unittest.TestCase):
    def payload(self) -> dict:
        return {
            "sessions_per_week": 4,
            "base_source": "user",
            "vdot": 51.0,
            "weeks": [
                {"week": 1, "weekly_km": 30, "sessions": [["L", 9]]},
                {"week": 2, "weekly_km": 30, "sessions": [["L", 9]]},
            ],
        }

    def test_missing_base_source_is_rejected(self) -> None:
        payload = self.payload()
        payload.pop("base_source")
        with self.assertRaises(ValueError) as ctx:
            d.plan_from_dict(payload)
        self.assertIn("base_source", str(ctx.exception))

    def test_vdot_is_not_silently_ignored(self) -> None:
        weeks, kwargs = d.plan_from_dict(self.payload())
        self.assertEqual(kwargs["vdot"], 51.0)
        result = d.audit_plan(weeks, **kwargs)  # type: ignore[arg-type]
        self.assertEqual(result.status, "passed", result.report())

    def test_altitude_is_forwarded_and_duplicate_pace_inputs_rejected(self) -> None:
        payload = self.payload()
        payload["altitude_m"] = 1524
        weeks, kwargs = d.plan_from_dict(payload)
        self.assertEqual(kwargs["altitude_m"], 1524.0)
        with self.assertRaises(ValueError):
            d.audit_plan(
                weeks,
                **kwargs,  # type: ignore[arg-type]
                paces=d.pace_set(51.0),
            )

    def test_as_dict_reports_status_and_unchecked(self) -> None:
        result = d.audit_plan(good_weeks(), 4, base_source="user")
        data = result.as_dict()
        self.assertEqual(data["status"], "incomplete")
        self.assertFalse(data["complete"])
        self.assertTrue(data["unchecked"])
        json.dumps(data, ensure_ascii=False)


class TestVdotRangeIsHard(unittest.TestCase):
    def test_fast_result_above_book_range_is_rejected(self) -> None:
        with self.assertRaises(d.VdotRangeError):
            d.vdot_from_race(5000.0, 600.0)

    def test_slow_result_below_book_range_is_rejected(self) -> None:
        with self.assertRaises(d.VdotRangeError):
            d.vdot_from_race(42195.0, 28800.0)

    def test_supported_result_still_49_81(self) -> None:
        self.assertAlmostEqual(d.vdot_from_race(5000.0, 1200.0), 49.81, delta=0.01)

    def test_race_time_bisection_still_round_trips(self) -> None:
        seconds = d.race_time(42195.0, 20.0)
        self.assertAlmostEqual(d.vdot_from_race(42195.0, seconds), 20.0, delta=0.01)

    def test_speed_inverse_rejects_a_negative_root(self) -> None:
        with self.assertRaises(d.DanielsError):
            d.speed_of_vo2(-5.0)


def complete_state() -> d.IntakeState:
    return (
        d.IntakeState()
        .set("goal_distance_km", 21.1)
        .set("race_date", "2027-03-21")
        .set("red_flags", ())
        .set("weekly_km", 40.0)
        .set("longest_recent_km", 15.0)
        .set("days_per_week", 5)
    )


class TestIntakeGates(unittest.TestCase):
    def test_explicit_none_result_is_not_ready(self) -> None:
        state = complete_state().set("recent_result", None)
        status = state.status()
        self.assertEqual(status.code, "need_result")
        self.assertFalse(status.can_fill_paces)
        with self.assertRaises(ValueError):
            d.paces_from_intake(state)

    def test_red_flag_state_cannot_get_paces(self) -> None:
        state = complete_state().set("recent_result", (5000.0, 1200.0))
        state.set("red_flags", ("膝盖疼",))
        self.assertEqual(state.status().code, "stopped")
        with self.assertRaises(ValueError) as ctx:
            d.paces_from_intake(state)
        self.assertIn("膝盖疼", str(ctx.exception))

    def test_incomplete_state_cannot_get_paces(self) -> None:
        state = d.IntakeState().set("recent_result", (5000.0, 1200.0))
        with self.assertRaises(ValueError) as ctx:
            d.paces_from_intake(state)
        self.assertIn("还没就绪", str(ctx.exception))


class TestAgeBoundary(unittest.TestCase):
    def test_plain_age_questions_hit_the_boundary(self) -> None:
        for query in (
            "按年龄调整配速",
            "年龄大怎么调整配速",
            "年龄对配速有影响吗",
            "怎么按年龄调整训练配速",
        ):
            with self.subTest(query=query):
                hit = d.boundary(query)
                self.assertIsNotNone(hit, query)
                self.assertEqual(hit.boundary_id, "age-sex-adjust")

    def test_age_heart_rate_question_keeps_its_topic(self) -> None:
        query = "为什么不能用 220 减年龄估最大心率"
        self.assertIsNone(d.boundary(query))
        self.assertEqual(d.search(query)[0].topic_id, "why-220-age-fails")

    def test_cli_no_longer_answers_with_altitude_topic(self) -> None:
        code, out, _ = run("explain", "年龄大怎么调整配速")
        self.assertEqual(code, 0)
        self.assertTrue(out.startswith("■ 按年龄或性别调整配速"))
        self.assertIn("不给年龄", out)


class TestCliHonestyAndRobustness(unittest.TestCase):
    def test_check_does_not_use_the_compliance_word(self) -> None:
        code, out, _ = run("check", "--weekly", "50", "T5")
        self.assertEqual(code, 0)
        self.assertIn("未发现超限", out)
        self.assertNotIn("合规", out)

    def test_progression_does_not_use_the_compliance_word(self) -> None:
        code, out, _ = run(
            "progression", "35", "35", "35", "35", "--sessions", "4"
        )
        self.assertEqual(code, 0)
        self.assertIn("未发现加量违规", out)
        self.assertNotIn("合规", out)

    def test_intake_bad_result_is_a_clean_error(self) -> None:
        code, _, err = run("intake", "--goal", "21.1", "--result", "5k")
        self.assertEqual(code, 1)
        self.assertNotIn("Traceback", err)
        self.assertIn("距离 时间", err)

    def test_audit_cli_missing_vdot_is_exit_one(self) -> None:
        payload = {
            "sessions_per_week": 4,
            "base_source": "user",
            "weeks": [
                {"week": 1, "weekly_km": 30, "sessions": [["L", 9]]},
                {"week": 2, "weekly_km": 30, "sessions": [["L", 9]]},
            ],
        }
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, "plan.json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            code, out, _ = run("audit", path)
        self.assertEqual(code, 1)
        self.assertIn("未检查", out)
        self.assertNotIn("通过：", out)


class TestCliJsonContract(unittest.TestCase):
    def test_vdot_and_paces_json(self) -> None:
        code, out, _ = run("vdot", "5k", "20:00", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["distance_m"], 5000.0)
        self.assertEqual(data["vdot"], 49.81)
        code, out, _ = run("paces", "49.8", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["vdot"], 49.8)
        self.assertIn("M_per_km", data)

    def test_check_json_says_time_limits_were_not_checked(self) -> None:
        code, out, _ = run("check", "--weekly", "64", "L10", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertFalse(data["time_limits_checked"])
        self.assertEqual(data["violations"], [])
        self.assertNotIn("passed", data)

    def test_explain_json_has_boundary_and_topics(self) -> None:
        code, out, _ = run("explain", "年龄大怎么调整配速", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(data["boundary"]["boundary_id"], "age-sex-adjust")
        code, out, _ = run("explain", "T 配速什么感觉", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertIsNone(data["boundary"])
        self.assertTrue(data["topics"])

    def test_topics_and_cite_json(self) -> None:
        code, out, _ = run("topics", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertEqual(len(data["topics"]), len(d.TOPICS))
        self.assertEqual(len(data["boundaries"]), len(d.BOUNDARIES))
        code, out, _ = run("cite", "--search", "长跑", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)
        self.assertTrue(data["hits"])
        code, out, _ = run("cite", "--list", "--json")
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(out))


if __name__ == "__main__":
    unittest.main()
