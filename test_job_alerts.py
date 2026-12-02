"""Run: python3 -m unittest"""
import email.message
import io
import time
import unittest
import urllib.error
from unittest import mock

import job_alerts as J


def make(title="Java Developer", text="Java, Spring Boot", jid="citi/job/X_1", source="Workday", company="Citi"):
    return J.job(source, jid, title, company, "Pune", "http://x", text, J.NOW)


def http_error(code):
    return urllib.error.HTTPError("http://x", code, "err", email.message.Message(), io.BytesIO(b""))


class Filters(unittest.TestCase):
    def test_education_is_not_experience(self):
        for edu in ("15 years full time education", "15 years of full-time education", "16 years of education"):
            self.assertEqual(J.required_years(f"Minimum 5 year(s) of experience. {edu} required"), (5.0, None))
        self.assertEqual(J.required_years("15 years of experience"), (15.0, None))

    def test_experience_rules_kept(self):
        for text, want in (("3+ years", True), ("5-10 years", True), ("6+ years", False), ("2-4 years", False)):
            self.assertEqual(J.evaluate(make(text="Java Spring Boot " + text))[0], want, text)

    def test_title_limited_to_another_country(self):
        for title, want in (("Java Engineer - US Remote", False), ("Java Engineer (Remote, UK)", False),
                            ("Java Engineer - Remote", True), ("Java Engineer, Remote India", True)):
            item = dict(make(title), where="Remote (Global)")
            self.assertEqual(J.evaluate(item)[0], want, title)

    def test_spring(self):
        ok, info = J.evaluate(make(text="Core Java"))
        self.assertTrue(ok)
        self.assertIn("Spring not stated", info["stack"])
        self.assertFalse(J.evaluate(make("Software Engineer", "Java"))[0])
        self.assertTrue(J.evaluate(make("Software Engineer", "Java, Spring, Hibernate"))[0])
        self.assertFalse(J.evaluate(make("Software Engineer", "Java. Starts Spring 2027"))[0])
        self.assertFalse(J.evaluate(make("Data Engineer - Java", "Java"))[0])
        self.assertFalse(J.evaluate(make("JavaScript Developer", "JavaScript"))[0])


class Dedupe(unittest.TestCase):
    def dup(self, a, b):
        return J.is_duplicate(b, {J.sent_key(a)})

    def test_different_requisitions_both_sent(self):
        self.assertFalse(self.dup(make(jid="citi/job/X_261012262"), make(jid="citi/job/X_261012008")))

    def test_same_requisition_listed_twice(self):
        self.assertTrue(self.dup(make(jid="citi/job/X_R-291731"), make(jid="citi/job/X_R-291731-1")))
        self.assertFalse(self.dup(make(jid="citi/job/X_R-291731"), make(jid="citi/job/X_R-291732")))

    def test_cross_source_and_aggregators(self):
        self.assertTrue(self.dup(make(), make(source="Adzuna", jid="9")))
        self.assertTrue(self.dup(make(source="Adzuna", jid="9"), make()))
        self.assertTrue(self.dup(make(source="Adzuna", jid="9"), make(source="Adzuna", jid="10")))
        self.assertFalse(self.dup(make(source="Adzuna", jid="9"), make(source="Adzuna", jid="9", company="FIS")))


class Workday(unittest.TestCase):
    def setUp(self):
        pacing = {"seconds_between_requests": 0, "retries": 2, "max_seconds": 60, "stop_after_blocked": 2}
        for p in (mock.patch.dict(J.CFG, {"workday_pacing": pacing, "workday": ["a/1/s|A", "b/1/s|B"]}),
                  mock.patch.object(J.time, "sleep")):
            p.start()
            self.addCleanup(p.stop)
        J.PARTIAL.clear()

    def test_429_is_retried(self):
        fn = mock.Mock(side_effect=[http_error(429), http_error(429), "ok"])
        self.assertEqual(J.workday_call(fn, time.time() + 60), "ok")

    def test_other_errors_are_not_retried(self):
        fn = mock.Mock(side_effect=http_error(404))
        with self.assertRaises(urllib.error.HTTPError):
            J.workday_call(fn, time.time() + 60)
        self.assertEqual(fn.call_count, 1)

    def test_deadline(self):
        with self.assertRaises(J.WorkdayTimeUp):
            J.workday_call(mock.Mock(), time.time() - 1)

    def test_one_company_failing_keeps_the_rest(self):
        def src(spec, *_):
            if spec.startswith("a"):
                raise RuntimeError("boom")
            return [make()]
        with mock.patch.object(J, "src_workday", src):
            out, failed = J.run_workday({"seen": {}}, {"left": 9})
        self.assertEqual((len(out), list(failed)), (1, ["workday/a/1/s|A"]))

    def test_stops_asking_when_blocked(self):
        calls = []

        def src(spec, *_):
            calls.append(spec)
            raise http_error(429)
        with mock.patch.dict(J.CFG, {"workday": [f"{c}/1/s|{c}" for c in "abcde"]}), \
                mock.patch.object(J, "src_workday", src):
            out, failed = J.run_workday({"seen": {}}, {"left": 9})
        self.assertEqual((len(calls), len(failed)), (2, 5))

    def test_stale_saved_location_is_looked_up_again(self):
        spec = "mastercard/1/CorporateCareers|MC"
        facet = {"facetParameter": "loc", "values": [{"descriptor": "Pune", "id": "new"}]}
        post = {"externalPath": "/job/J_1", "title": "Java Developer", "postedOn": "Posted Today"}
        pages = [{"jobPostings": []}, {"facets": [facet]}, {"jobPostings": [post]}]
        with mock.patch.object(J, "post_json", side_effect=pages), \
                mock.patch.object(J, "get_json", return_value={"jobPostingInfo": {}}):
            self.assertEqual(len(J.src_workday(spec, {"seen": {}}, {"left": 9}, time.time() + 60)), 1)

    def test_blocked_midway_keeps_jobs_already_read(self):
        facet = {"facetParameter": "loc", "values": [{"descriptor": "Pune", "id": "1"}]}
        posts = [{"externalPath": f"/job/J_{i}", "title": "Java Developer", "postedOn": "Posted Today"} for i in (1, 2)]
        with mock.patch.object(J, "post_json", return_value={"facets": [facet], "jobPostings": posts}), \
                mock.patch.object(J, "get_json", side_effect=[{"jobPostingInfo": {}}] + [http_error(429) for _ in range(3)]):
            out = J.src_workday("a/1/s|A", {"seen": {}}, {"left": 9}, time.time() + 60)
        self.assertEqual((len(out), len(J.PARTIAL)), (1, 1))


class State(unittest.TestCase):
    def test_migration_forgets_rejections_keeps_sent_runs(self):
        raw = '{"meta":{},"seen":{"Workday:sent":5,"key:a|b|Pune":5,"Workday:rejected":6}}'
        with mock.patch("builtins.open", mock.mock_open(read_data=raw)):
            state = J.load_state()
        self.assertEqual(state["seen"], {"Workday:sent": 5})
        self.assertEqual(state["meta"]["version"], J.STATE_VERSION)

    def test_warns_once_then_clears(self):
        state = {"meta": {"health": {"x": {"since": J.NOW - 90000, "runs": 4, "warned": 0}}}}
        text, due = J.update_health(state, {"x": "429"}, ["x"])
        self.assertIn("x: 429", text)
        state["meta"]["health"]["x"]["warned"] = int(J.NOW)
        self.assertIsNone(J.update_health(state, {"x": "429"}, ["x"])[0])
        J.update_health(state, {}, ["x"])
        self.assertEqual(state["meta"]["health"], {})

    def test_failed_delivery_turns_run_red_and_saves(self):
        with mock.patch.object(J, "load_state", return_value={"seen": {}, "meta": {}}), \
                mock.patch.object(J, "collect", return_value=([make()], {}, ["a"])), \
                mock.patch.object(J, "send_alert", side_effect=RuntimeError("down")), \
                mock.patch.object(J, "save_state") as save, mock.patch("sys.argv", ["x"]):
            self.assertEqual(J.main(), 1)
        self.assertEqual(save.call_args[0][0]["seen"], {})


class Health(unittest.TestCase):
    def test_partly_blocked_source_counts_as_failing(self):
        def collect(state, *_):
            J.PARTIAL.append(("workday/x", "429"))
            return [], {}, ["workday/x"]
        with mock.patch.object(J, "load_state", return_value={"seen": {}, "meta": {}}), \
                mock.patch.object(J, "collect", collect), \
                mock.patch.object(J, "save_state") as save, mock.patch("sys.argv", ["x"]):
            self.assertEqual(J.main(), 0)
        self.assertIn("workday/x", save.call_args[0][0]["meta"]["health"])


class Split(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.dict(J.WORKDAY_STATS, {"stopped": False}),
                  mock.patch.object(J, "src_remoteok", return_value=[])):
            p.start()
            self.addCleanup(p.stop)

    def test_only_workday_touches_nothing_else(self):
        with mock.patch.object(J, "run_workday", return_value=([], {})), \
                mock.patch.object(J, "get_json", side_effect=AssertionError("network")):
            _, failed, names = J.collect({"seen": {}, "meta": {}}, use_others=False)
        self.assertFalse(failed)
        self.assertTrue(names and all(n.startswith("workday/") for n in names))

    def test_skip_workday(self):
        boards = {k: [] for k in ("greenhouse", "lever", "ashby", "smartrecruiters")}
        with mock.patch.dict(J.CFG, boards), mock.patch.object(J, "run_workday") as wd, \
                mock.patch.object(J, "http_get", side_effect=OSError):
            _, _, names = J.collect({"seen": {}, "meta": {}}, use_workday=False)
        wd.assert_not_called()
        self.assertFalse([n for n in names if n.startswith("workday/")])

    def test_pause_grows_caps_and_resets(self):
        state = {"seen": {}, "meta": {}}
        J.WORKDAY_STATS["stopped"] = True
        got = []
        for _ in range(6):
            J.update_workday_pause(state)
            got.append(state["meta"]["workday_pause"]["minutes"])
        self.assertEqual(got, [30, 60, 120, 240, 360, 360])
        with mock.patch.object(J, "run_workday") as wd:
            J.collect(state, use_others=False)
        wd.assert_not_called()
        J.WORKDAY_STATS["stopped"] = False
        J.update_workday_pause(state)
        self.assertFalse(J.workday_paused(state))

    def test_pause_does_not_reset_failure_clock(self):
        name = "workday/" + J.CFG["workday"][0]
        state = {"meta": {"health": {name: {"since": 1, "runs": 2, "warned": 0}}}}
        J.update_health(state, {}, [])
        self.assertIn(name, state["meta"]["health"])


if __name__ == "__main__":
    unittest.main()
