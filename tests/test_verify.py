"""정답을 아는 작은 저장소로 판정기가 맞게 판정하는지 확인한다."""
import contextlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "skills" / "verify-loop" / "verify.py"
spec = importlib.util.spec_from_file_location("verify", SOURCE)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)

BUGGY = "def order(stock, quantity):\n    return stock - quantity\n"
FIXED = """def order(stock, quantity):
    if quantity > stock:
        raise ValueError("재고 부족")
    return stock - quantity
"""
OLD_TEST = """import unittest
from shop import order

class OrderTest(unittest.TestCase):
    def test_remaining(self):
        self.assertEqual(order(5, 2), 3)
"""
GOOD_TEST = OLD_TEST + """
    def test_over_stock(self):
        with self.assertRaises(ValueError):
            order(1, 2)
"""
WEAK_TEST = OLD_TEST + """
    def test_over_stock(self):
        order(2, 1)
"""
FLAKY_TEST = """import pathlib
""" + OLD_TEST + """
    def test_over_stock(self):
        seen = pathlib.Path("seen")
        if seen.exists():
            return
        seen.touch()
        with self.assertRaises(ValueError):
            order(1, 2)
"""
# 구현에 재고 확인이 있는지에 따라 한쪽에서만 건너뛴다.
SKIP_TEST = "import inspect\n" + GOOD_TEST.replace("    def test_over_stock(self):\n", """    def test_over_stock(self):
        if ("raise" in inspect.getsource(order)) == SKIP_WHEN_FIXED:
            self.skipTest("환경 없음")
""")
EXTERNAL_TEST = GOOD_TEST + """
    @unittest.skip("외부 연동 환경 없음")
    def test_external(self):
        pass
"""

OVER_STOCK = {"test": "test_shop.OrderTest.test_over_stock", "expected_failure": "ValueError not raised"}
REMAINING = {"test": "test_shop.OrderTest.test_remaining", "expected_failure": "ValueError not raised"}


class LoopCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name).resolve()
        # 검토 자료가 시스템 임시 폴더에 남지 않게 한다.
        tempfile.tempdir = str(root)
        self.addCleanup(setattr, tempfile, "tempdir", None)
        self.repo = root / "shop"
        self.repo.mkdir()
        verify.EVIDENCE = root / "evidence"
        self.task = verify.EVIDENCE / "shop" / "over-stock"
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "tester")
        self.git("config", "user.email", "tester@example.com")
        self.config = {
            "test_command": f"{sys.executable} -m unittest -v {{test}}",
            "suite_command": f"{sys.executable} -m unittest -v",
            "ran_pattern": r"Ran [1-9]\d* test",
            "passed_pattern": r"\({test}\) \.\.\. ok",
            "test_paths": ["test_*.py"],
            "forbidden_paths": ["migrations/*"],
            "timeout_seconds": 30,
        }
        self.write("verify.json", json.dumps(self.config))
        self.write("shop.py", BUGGY)
        self.write("test_shop.py", OLD_TEST)
        self.base = self.commit("base")
        self.run_loop("init")
        self.criteria()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True, capture_output=True, text=True).stdout

    def write(self, name, text):
        path = self.repo / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "--allow-empty", "-m", message)
        return self.git("rev-parse", "HEAD").strip()

    def criteria(self, **changes):
        values = {"goal": "재고보다 많이 주문하면 거절한다", "must_keep": [], "tests": [OVER_STOCK],
                  "runs": {"before": 2, "after": 2}}
        (self.task / "criteria.json").write_text(json.dumps({**values, **changes}), encoding="utf-8")

    def run_loop(self, command, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = verify.main([command, "--repo", str(self.repo), "--task", "over-stock", *map(str, args)])
        self.output = output.getvalue()
        return code

    def check(self, *args):
        return self.run_loop("check", "--base", self.base, *args)

    def last(self):
        return verify.load_rounds(self.task)[-1]

    def change(self, implementation, test):
        self.write("shop.py", implementation)
        self.write("test_shop.py", test)
        return self.commit("비밀 결론: 이 수정은 완벽하다")

    def assert_verdict(self, code, verdict, cause):
        self.assertEqual((code, self.last()["verdict"], self.last()["cause"]), (verify.EXIT[verdict], verdict, cause),
                         self.output)


class RevertTest(LoopCase):
    def test_결함을_잡는_테스트와_올바른_수정은_통과한다(self):
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "통과", "테스트가 결함을 잡고 수정이 효과가 있음")
        self.assertEqual(self.last()["runs"][OVER_STOCK["test"]], {"before": ["기대한 실패"] * 2, "after": ["성공"] * 2})

    def test_테스트_중_하나라도_결함을_못_잡으면_실패다(self):
        self.criteria(tests=[OVER_STOCK, REMAINING])
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "실패", "테스트가 결함을 잡지 못함")

    def test_결함을_못_잡는_테스트는_실패다(self):
        self.change(FIXED, WEAK_TEST)
        self.assert_verdict(self.check(), "실패", "테스트가 결함을 잡지 못함")

    def test_결함이_남은_수정은_실패다(self):
        self.change(BUGGY + "\n# 고친 척\n", GOOD_TEST)
        self.assert_verdict(self.check(), "실패", "수정이 충분하지 않음")

    def test_수정_전_실행_오류는_미측정이다(self):
        self.change(FIXED + "\nLIMIT = 1\n", GOOD_TEST.replace("import order", "import LIMIT, order"))
        self.assert_verdict(self.check(), "미측정", "수정 전 실패가 기대한 오류가 아님")

    def test_수정_전_결과가_섞이면_미측정이다(self):
        self.change(FIXED, FLAKY_TEST)
        self.assert_verdict(self.check(), "미측정", "수정 전 결과가 일정하지 않음")

    def test_테스트가_실행되지_않으면_종료_코드가_0이어도_미측정이다(self):
        self.write("verify.json", json.dumps({**self.config, "test_command": "true {test}"}))
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "미측정", "수정 후 테스트를 실행하지 못함")

    def test_지정한_테스트를_건너뛰면_종료_코드가_0이어도_미측정이다(self):
        for fixed, cause in ((True, "지정한 테스트의 성공을 확인하지 못함"), (False, "수정 전 테스트를 실행하지 못함")):
            self.change(FIXED, SKIP_TEST.replace("SKIP_WHEN_FIXED", str(fixed)))
            self.assert_verdict(self.check(), "미측정", cause)

    def test_지정한_테스트_대신_다른_테스트만_실행되면_미측정이다(self):
        only = self.config["test_command"].replace("{test}", OVER_STOCK["test"])
        self.write("verify.json", json.dumps({**self.config, "test_command": only}))
        self.change(FIXED, GOOD_TEST)
        # 이름의 앞부분만 같은 테스트도 다른 테스트다.
        for other in (REMAINING, {**OVER_STOCK, "test": "test_shop.OrderTest.test_over"}):
            self.criteria(tests=[OVER_STOCK, other])
            self.assert_verdict(self.check("--reason", "시험"), "미측정", "지정한 테스트의 성공을 확인하지 못함")
            self.assertEqual(self.last()["runs"][OVER_STOCK["test"]]["after"], ["성공"] * 2)

    def test_이름의_일부만_같은_테스트의_성공을_세지_않는다(self):
        config = {**self.config, "passed_pattern": "PASSED {test}|{test} PASSED"}
        for line, result in (("PASSED shop.test_a", "성공"), ("PASSED shop.test_all", "성공 기록 없음"),
                             ("shop.test_a PASSED", "성공"), ("big_shop.test_a PASSED", "성공 기록 없음")):
            self.assertEqual(verify.classify(0, f"Ran 1 test\n{line}", config, {**OVER_STOCK, "test": "shop.test_a"}),
                             result, line)

    def test_함께_실행된_다른_테스트의_실패를_지정한_테스트의_실패로_세지_않는다(self):
        self.write("verify.json", json.dumps({**self.config, "test_command": self.config["suite_command"]}))
        self.criteria(tests=[OVER_STOCK, REMAINING])
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "미측정", "수정 전 실패가 기대한 오류가 아님")

    def test_성공_기록이_테스트를_가리키지_않는_설정은_받지_않는다(self):
        self.write("verify.json", json.dumps({**self.config, "passed_pattern": "OK"}))
        self.change(FIXED, GOOD_TEST)
        self.assertEqual(self.check(), verify.REFUSED)

    def test_시간이_초과되면_미측정이다(self):
        self.write("verify.json", json.dumps({**self.config, "test_command": "sleep 30 # {test}", "timeout_seconds": 1}))
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "미측정", "수정 후 테스트를 실행하지 못함")

    def test_기존_테스트가_깨지면_실패다(self):
        self.change(FIXED.replace("stock - quantity", "stock"), GOOD_TEST)
        self.assert_verdict(self.check(), "실패", "기존 테스트가 실패함")

    def test_건너뛴_기존_테스트를_통과시키되_이름을_알린다(self):
        self.write("verify.json", json.dumps({**self.config, "skipped_pattern": r"\((\S+)\) \.\.\. skipped"}))
        self.change(FIXED, EXTERNAL_TEST)
        self.assertEqual(self.check(), 0)
        self.assertEqual(self.last()["skipped"], ["test_shop.OrderTest.test_external"])
        self.assertIn("건너뛴 기존 테스트 1개: test_shop.OrderTest.test_external", self.output)
        self.run_loop("status")
        self.assertIn("test_shop.OrderTest.test_external", self.output)

    def test_기존_테스트가_깨져도_건너뛴_테스트를_알린다(self):
        self.write("verify.json", json.dumps({**self.config, "skipped_pattern": r"\((\S+)\) \.\.\. skipped"}))
        self.change(FIXED.replace("stock - quantity", "stock"), EXTERNAL_TEST)
        self.assert_verdict(self.check(), "실패", "기존 테스트가 실패함")
        self.assertIn("건너뛴 기존 테스트 1개", self.output)

    def test_건너뛴_테스트가_없는_것과_확인하지_않은_것을_구분한다(self):
        self.change(FIXED, EXTERNAL_TEST)
        self.assertEqual(self.check(), 0)
        self.assertIn("건너뛴 기존 테스트: 확인 안 함", self.output)
        self.write("verify.json", json.dumps({**self.config, "skipped_pattern": r"\((\S+)\) \.\.\. skipped"}))
        self.change(FIXED, GOOD_TEST)
        self.assertEqual(self.check("--reason", "시험"), 0)
        self.assertIn("건너뛴 기존 테스트: 없음", self.output)

    def test_잘못된_정규식은_테스트를_돌리기_전에_거부한다(self):
        self.write("verify.json", json.dumps({**self.config, "skipped_pattern": "("}))
        self.change(FIXED, GOOD_TEST)
        self.assertEqual(self.check(), verify.REFUSED)
        self.assertFalse((self.task / "logs").exists())

    def test_금지_영역을_바꾸면_실패다(self):
        self.write("migrations/1.sql", "DROP TABLE orders;")
        self.change(FIXED, GOOD_TEST)
        self.assert_verdict(self.check(), "실패", "금지 영역을 변경함")

    def test_새로_추가한_구현_파일도_되돌린다(self):
        optional = "try:\n    from rules import check\nexcept ImportError:\n    check = lambda *_: None\n\n"
        self.write("shop.py", optional + BUGGY.replace("    return", "    check(stock, quantity)\n    return"))
        self.base = self.commit("optional rules")
        self.write("rules.py", FIXED.replace("order", "check"))
        self.write("test_shop.py", GOOD_TEST)
        self.commit("add rules")
        self.assert_verdict(self.check(), "통과", "테스트가 결함을 잡고 수정이 효과가 있음")

    def test_이름을_바꾼_구현_파일도_되돌린다(self):
        self.git("mv", "shop.py", "store.py")
        self.write("store.py", FIXED)
        self.write("shop.py", "from store import order\n")
        self.write("test_shop.py", GOOD_TEST)
        self.commit("move")
        self.assert_verdict(self.check(), "통과", "테스트가 결함을 잡고 수정이 효과가 있음")

    def test_대상_저장소는_바뀌지_않는다(self):
        self.change(FIXED, GOOD_TEST)
        state = lambda: [self.git(*a) for a in (("status", "--porcelain", "--ignored"), ("worktree", "list"),
                                                ("for-each-ref",), ("rev-parse", "HEAD"))]
        before = state()
        self.check()
        self.assertEqual(state(), before)

    def test_연결된_워크트리에서도_원래_저장소_이름으로_기록한다(self):
        self.change(FIXED, GOOD_TEST)
        linked = self.repo.parent / "linked"
        self.git("worktree", "add", "-q", "--detach", str(linked))
        self.repo = linked
        self.assert_verdict(self.check(), "통과", "테스트가 결함을 잡고 수정이 효과가 있음")


class StopTest(LoopCase):
    def test_같은_원인으로_세_번_실패하면_멈추고_이유가_있어야_재개한다(self):
        for _ in range(3):
            self.change(FIXED, WEAK_TEST)
            self.assertEqual(self.check(), 1)
        self.assertTrue(self.last()["stopped"])
        self.change(FIXED, GOOD_TEST)
        self.assertEqual(self.check(), verify.REFUSED)
        self.assertEqual(len(verify.load_rounds(self.task)), 3)
        self.assertEqual(self.check("--reason", "테스트 방향을 바꾼다"), 0)

    def test_기준을_바꾸면_이유_없이_진행하지_않는다(self):
        self.change(FIXED, WEAK_TEST)
        self.check()
        for changed in ({"tests": [{**OVER_STOCK, "expected_failure": "."}]}, {"tests": [REMAINING]},
                        {"goal": "쉬운 목표"}, {"runs": {"before": 1, "after": 1}}):
            self.criteria(**changed)
            self.assertEqual(self.check(), verify.REFUSED, changed)

    def test_테스트를_추가하는_기준_변경은_허용한다(self):
        self.change(FIXED, WEAK_TEST)
        self.check()
        self.criteria(tests=[OVER_STOCK, REMAINING])
        self.assertEqual(self.check(), 1)

    def test_설정을_바꿔도_이유_없이_진행하지_않는다(self):
        self.change(FIXED, WEAK_TEST)
        self.check()
        self.write("verify.json", json.dumps({**self.config, "ran_pattern": "."}))
        self.assertEqual(self.check(), verify.REFUSED)

    def test_회차_사이에_바뀐_테스트를_알린다(self):
        self.change(FIXED, WEAK_TEST)
        self.check()
        self.change(FIXED, GOOD_TEST)
        self.check()
        self.assertEqual(self.last()["tests_changed"], ["test_shop.py"])


CONFIRMED = {"status": "확인함", "how": "order(1, 2)를 실행해 ValueError를 확인"}
NOT_CONFIRMED = {"status": "확인 못함", "how": "DB를 띄우지 못함"}


class ReviewTest(LoopCase):
    def packet(self):
        self.change(FIXED, GOOD_TEST)
        self.check()
        return Path(self.last()["packet"])

    def submit(self, packet, *findings, checked=("재고 경계값",), conditions=None, not_checked=(), observations=[]):
        conditions = {"goal": CONFIRMED} if conditions is None else conditions
        (packet / "review.json").write_text(
            json.dumps({"conditions": conditions, "checked": list(checked), "not_checked": list(not_checked),
                        "observations": observations, "findings": list(findings)}), encoding="utf-8")
        return self.run_loop("review", "--packet", packet)

    def test_검토_자료에_커밋_메시지와_이력이_없다(self):
        packet = self.packet()
        self.assertEqual((packet / "before" / "shop.py").read_text(encoding="utf-8"), BUGGY)
        self.assertEqual((packet / "after" / "shop.py").read_text(encoding="utf-8"), FIXED)
        self.assertEqual(list(packet.rglob(".git")), [])
        self.assertFalse([p for p in packet.rglob("*") if p.is_file() and "비밀 결론" in p.read_text(encoding="utf-8")])

    def test_재현된_지적이_없으면_사람에게_넘긴다(self):
        self.assertEqual(self.submit(self.packet()), 0)
        self.assertIn("사람", self.last()["next"])

    def test_재현된_지적이_있으면_실패다(self):
        finding = {"claim": "음수 수량을 허용한다", "repro": "order(1, -1)", "observed": "2", "status": "재현됨"}
        self.assert_verdict(self.submit(self.packet(), finding), "실패", "검토에서 결함이 재현됨")

    def test_확인하지_못한_지적이_있으면_미측정이다(self):
        finding = {"claim": "동시 주문이 위험하다", "status": "미확인"}
        self.assert_verdict(self.submit(self.packet(), finding), "미측정", "확인하지 못한 지적이 남음")

    def test_필수_조건을_확인하지_못하면_지적이_없어도_미측정이다(self):
        self.criteria(must_keep=["남은 재고를 맞게 계산한다"])
        packet = self.packet()
        self.assertEqual(json.loads((packet / "criteria.json").read_text(encoding="utf-8"))["conditions"],
                         {"goal": "재고보다 많이 주문하면 거절한다", "keep-1": "남은 재고를 맞게 계산한다"})
        code = self.submit(packet, conditions={"goal": CONFIRMED, "keep-1": NOT_CONFIRMED})
        self.assert_verdict(code, "미측정", "필수 조건을 확인하지 못함")
        self.assertIn("남은 재고를 맞게 계산한다", self.output)

    def test_필수_조건을_확인하지_못해도_재현된_결함이_먼저다(self):
        finding = {"claim": "음수 수량을 허용한다", "repro": "order(1, -1)", "observed": "2", "status": "재현됨"}
        self.assert_verdict(self.submit(self.packet(), finding, conditions={"goal": NOT_CONFIRMED}),
                            "실패", "검토에서 결함이 재현됨")

    def test_필수_조건의_결과가_빠졌거나_근거가_없으면_받지_않는다(self):
        packet = self.packet()
        for conditions in ({}, {"goal": {"status": "확인함"}}, {"goal": {"status": "아마도", "how": "읽음"}}):
            self.assertEqual(self.submit(packet, conditions=conditions), verify.REFUSED, conditions)

    def test_필수가_아닌_미확인_범위는_통과시키되_알린다(self):
        self.assertEqual(self.submit(self.packet(), not_checked=["HTTP 전체 경로"]), 0)
        self.assertIn("HTTP 전체 경로", self.output)

    def test_조건_위반이_아닌_관찰은_통과시키되_알린다(self):
        self.assertEqual(self.submit(self.packet(), observations=["기존 테스트가 결함을 더는 잡지 못한다"]), 0)
        self.assertIn("검토자의 관찰: 기존 테스트가 결함을 더는 잡지 못한다", self.output)
        self.run_loop("status")
        self.assertIn("기존 테스트가 결함을 더는 잡지 못한다", self.output)

    def test_관찰_항목이_빠진_검토는_받지_않는다(self):
        packet = self.packet()
        for observations in (None, "없음"):
            self.assertEqual(self.submit(packet, observations=observations), verify.REFUSED, observations)
            self.assertIn("observations", self.output)

    def test_check_뒤에_기준을_늘리면_검토_전에_다시_검사한다(self):
        packet = self.packet()
        self.criteria(tests=[OVER_STOCK, REMAINING])
        self.assertEqual(self.submit(packet), verify.REFUSED)

    def test_근거_없는_검토는_받지_않는다(self):
        packet = self.packet()
        self.assertEqual(self.submit(packet, checked=()), verify.REFUSED)
        self.assertEqual(self.submit(packet, {"claim": "문제 없음", "status": "재현 안 됨"}), verify.REFUSED)

    def test_이전_회차의_검토_자료는_받지_않는다(self):
        old = self.packet()
        self.packet()
        self.assertEqual(self.submit(old), verify.REFUSED)

    def test_다른_작업의_검토_자료는_받지_않는다(self):
        packet = self.packet()
        other = verify.EVIDENCE / "shop" / "other"
        other.mkdir()
        (other / "criteria.json").write_bytes((self.task / "criteria.json").read_bytes())
        repo = ["--repo", str(self.repo), "--task", "other"]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(verify.main(["check", *repo, "--base", self.base]), 0)
        (packet / "review.json").write_text(
            json.dumps({"conditions": {"goal": CONFIRMED}, "checked": ["경계값"], "observations": [], "findings": []}),
            encoding="utf-8")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(verify.main(["review", *repo, "--packet", str(packet)]), verify.REFUSED)

    def test_되돌리기를_통과하지_못하면_검토를_받지_않는다(self):
        packet = self.packet()
        self.change(FIXED, WEAK_TEST)
        self.check()
        self.assertEqual(self.submit(packet), verify.REFUSED)


if __name__ == "__main__":
    unittest.main()
