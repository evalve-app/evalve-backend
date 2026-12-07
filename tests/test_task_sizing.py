"""Task size selection and the optional Start Loop override."""

import unittest
from dataclasses import asdict, replace
from unittest.mock import patch

from evalve_backend import task_sizing
from evalve_backend.settings import Settings
from evalve_backend.task_sizing import TaskSize, choose_task_size, read_task_size
from fake_kitaru import FakeKitaru
from helpers import client
from memory_store import MemoryStore
from test_loops_api import FakeSteps
from test_settings import ENV, FARGATE
from test_steps import FARGATE as FARGATE_APP, LOOPS, OWNER, START

DEFAULT = TaskSize(1024, 4096, 10, "default")
OVERRIDE = {"cpu": 4096, "memory": 8192, "max_replays": 12}


class TaskSizeSelectionTest(unittest.TestCase):
    def test_all_pilot_rows_are_off(self):
        settings = Settings.from_environment(ENV | FARGATE).fargate
        for size in (1, 2, 3, 4, 12, 13, 20, 21, 22, 40):
            with self.subTest(size=size):
                self.assertEqual(choose_task_size(size, settings), DEFAULT)

    def test_enabled_rows_use_their_own_boundaries_and_the_configured_cap(self):
        rows = tuple(replace(row, enabled=True) for row in task_sizing.PILOT_SIZES)
        table = {
            1: (1024, 4096, 1),
            2: (2048, 4096, 2), 3: (2048, 4096, 3),
            4: (4096, 8192, 4), 12: (4096, 8192, 10),
            13: (4096, 8192, 10), 20: (4096, 8192, 10),
            21: (8192, 16384, 10), 22: (8192, 16384, 10), 40: (8192, 16384, 10),
        }
        settings = Settings.from_environment(ENV | FARGATE).fargate
        with patch.object(task_sizing, "PILOT_SIZES", rows):
            for size, expected in table.items():
                with self.subTest(size=size):
                    self.assertEqual(choose_task_size(size, settings), TaskSize(*expected, "sized"))
            self.assertEqual(choose_task_size(40, replace(settings, max_replays=16)),
                             TaskSize(8192, 16384, 12, "sized"))

    def test_a_disabled_matching_row_does_not_fall_through_to_a_smaller_enabled_row(self):
        rows = (replace(task_sizing.PILOT_SIZES[0], enabled=True), *task_sizing.PILOT_SIZES[1:])
        with patch.object(task_sizing, "PILOT_SIZES", rows):
            settings = Settings.from_environment(ENV | FARGATE).fargate
            self.assertEqual(choose_task_size(2, settings), DEFAULT)

    def test_null_uses_the_configured_defaults_and_a_saved_size_wins_over_new_defaults(self):
        settings = Settings.from_environment(ENV | FARGATE | {"EVALVE_LOOP_TASK_MAX_REPLAYS": "7"}).fargate
        self.assertEqual(read_task_size({"task_size": None}, settings), TaskSize(1024, 4096, 7, "default"))
        self.assertEqual(read_task_size({"task_size": asdict(DEFAULT)}, settings), DEFAULT)


class StartTaskSizeTest(unittest.TestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(OWNER["Authorization"])
        self.store = MemoryStore()

    def api(self, *, override=False, fargate=False, cohort_size=1):
        settings = FARGATE_APP if fargate else {}
        steps = FakeSteps(self.store) if fargate else None
        if steps is not None:
            steps.cohort_size = cohort_size
        return self.enterContext(client(self.kitaru, store=self.store,
                                        loop_steps=steps,
                                        app_settings=settings | {"allow_task_size_override": override}))

    def start(self, api, **changes):
        return api.post(LOOPS, headers=OWNER | {"Idempotency-Key": "start"}, json=START | changes)

    def test_start_stores_the_size_and_an_idempotent_retry_does_not_choose_again(self):
        api = self.api()
        first = self.start(api)
        self.assertEqual(first.status_code, 201, first.text)
        self.assertEqual(first.json()["task_size"], asdict(DEFAULT))
        saved = self.store.get_loop(None, first.json()["loop_id"])
        self.assertEqual(saved["task_size"], first.json()["task_size"])
        with patch("evalve_backend.loops_api.choose_task_size", side_effect=AssertionError("reselected")):
            again = self.start(api)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["task_size"], first.json()["task_size"])

    def test_start_persists_an_enabled_pilot_row_and_retries_use_it_after_the_row_is_disabled(self):
        api = self.api(fargate=True, cohort_size=13)
        rows = tuple(replace(row, enabled=row.first_session_count == 13) for row in task_sizing.PILOT_SIZES)
        with patch.object(task_sizing, "PILOT_SIZES", rows):
            first = self.start(api)
        self.assertEqual(first.status_code, 201, first.text)
        expected = {"cpu": 4096, "memory": 8192, "max_replays": 10, "reason": "sized"}
        self.assertEqual(first.json()["task_size"], expected)
        self.assertEqual(self.store.get_loop(None, first.json()["loop_id"])["task_size"], expected)
        again = self.start(api)
        self.assertEqual(again.status_code, 200, again.text)
        self.assertEqual(again.json()["task_size"], expected)

    def test_only_the_exact_environment_value_enables_overrides(self):
        for value, expected in (("1", True), ("true", False), ("0", False)):
            with self.subTest(value=value):
                settings = Settings.from_environment(ENV | {"EVALVE_ALLOW_TASK_SIZE_OVERRIDE": value})
                self.assertEqual(settings.allow_task_size_override, expected)
        self.assertFalse(Settings.from_environment(ENV).allow_task_size_override)

    def test_override_is_refused_by_default_or_with_an_invalid_cpu_memory_pair(self):
        disabled = self.start(self.api(fargate=True), task_size=OVERRIDE)
        self.assertEqual(disabled.status_code, 403)
        self.assertIn("EVALVE_ALLOW_TASK_SIZE_OVERRIDE", disabled.json()["detail"])
        invalid = self.start(self.api(override=True, fargate=True), task_size=OVERRIDE | {"memory": 4096})
        self.assertEqual(invalid.status_code, 422, invalid.text)
        self.assertIn("Fargate pair", invalid.json()["detail"])
        self.assertEqual(self.store.list_loops(None), [])

    def test_accepted_override_is_stored_without_clamping_and_part_of_idempotency(self):
        api = self.api(override=True, fargate=True)
        first = self.start(api, task_size=OVERRIDE)
        self.assertEqual(first.status_code, 201, first.text)
        expected = OVERRIDE | {"reason": "override"}
        self.assertEqual(first.json()["task_size"], expected)
        self.assertEqual(self.store.get_loop(None, first.json()["loop_id"])["task_size"], expected)
        self.assertEqual(self.start(api, task_size=OVERRIDE).status_code, 200)
        self.assertEqual(self.start(api, task_size=OVERRIDE | {"max_replays": 5}).status_code, 409)
        disabled = self.api(fargate=True)
        self.assertEqual(self.start(disabled, task_size=OVERRIDE).json()["task_size"], expected)
        self.assertEqual(self.start(disabled, task_size=OVERRIDE | {"max_replays": 5}).status_code, 409)
        fresh = disabled.post(LOOPS, headers=OWNER | {"Idempotency-Key": "fresh"}, json=START | {"task_size": OVERRIDE})
        self.assertEqual(fresh.status_code, 403)
        self.assertEqual(len(self.store.list_loops(None)), 1)

    def test_kitaru_stores_default_metadata_and_refuses_an_override_even_with_the_flag(self):
        api = self.api(override=True)
        rows = tuple(replace(row, enabled=True) for row in task_sizing.PILOT_SIZES)
        with patch.object(task_sizing, "PILOT_SIZES", rows):
            denied = self.start(api, task_size=OVERRIDE)
            self.assertEqual(denied.status_code, 422)
            self.assertEqual(self.store.list_loops(None), [])
            reply = self.start(api)
        self.assertEqual(reply.status_code, 201, reply.text)
        self.assertEqual(reply.json()["task_size"], asdict(DEFAULT))
