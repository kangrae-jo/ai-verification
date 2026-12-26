#!/usr/bin/env python3
"""검증 루프의 판정기. 사용법과 설정 형식은 같은 폴더의 SKILL.md에 있다."""
import argparse
import datetime
import fnmatch
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
EVIDENCE = HERE.parents[1] / "evidence"
PASS, FAIL, UNMEASURED = "통과", "실패", "미측정"
EXIT = {PASS: 0, FAIL: 1, UNMEASURED: 2}
REFUSED = 3
SAME_CAUSE_LIMIT = 3

CONFIG_KEYS = {"test_command", "suite_command", "ran_pattern", "passed_pattern", "test_paths", "forbidden_paths",
               "timeout_seconds"}
CRITERIA = {
    "goal": "",
    "must_keep": [],
    "tests": [{"test": "", "expected_failure": ""}],
    "runs": {"before": 1, "after": 1},
}


class Refused(Exception):
    """판정을 시작할 수 없는 상태. 통과로 처리하지 않는다."""


def git(repo, *args):
    done = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise Refused(f"git {args[0]} 실패: {done.stderr.strip()}")
    return done.stdout


def names(output):
    return [name for name in output.split("\0") if name]


def matches(path, patterns):
    return any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def task_dir(repo, task):
    if not re.fullmatch(r"\w[\w.-]*", task):
        raise Refused("작업 이름에는 글자, 숫자, 점, 밑줄, 하이픈만 쓴다.")
    # 워크트리에서 실행해도 원래 저장소 이름을 쓴다.
    common = git(repo, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
    return EVIDENCE / Path(common).parent.name / task


def load_config(repo):
    path = repo / "verify.json"
    if not path.exists():
        raise Refused(f"설정 파일이 없다: {path}")
    config = json.loads(path.read_text(encoding="utf-8"))
    missing = CONFIG_KEYS - config.keys()
    if missing:
        raise Refused(f"verify.json에 빠진 항목: {', '.join(sorted(missing))}")
    if "{test}" not in config["passed_pattern"]:
        raise Refused("passed_pattern에는 테스트 이름이 들어갈 {test}가 필요하다.")
    # 전체 테스트가 끝난 뒤에야 쓰므로 잘못된 정규식을 미리 걸러 낸다.
    re.compile(config.get("skipped_pattern", ""))
    return config


def load_criteria(directory):
    path = directory / "criteria.json"
    if not path.exists():
        raise Refused("기준 파일이 없다. init을 먼저 실행한다.")
    criteria = json.loads(path.read_text(encoding="utf-8"))
    tests = criteria.get("tests")
    if not criteria.get("goal") or not tests or not all(t.get("test") and t.get("expected_failure") for t in tests):
        raise Refused("criteria.json에 goal과 tests의 test, expected_failure를 모두 채운다.")
    if min(criteria["runs"]["before"], criteria["runs"]["after"]) < 1:
        raise Refused("반복 횟수는 1 이상이어야 한다.")
    return criteria


def required_conditions(criteria):
    """검토자가 빠짐없이 확인할 조건. 이름으로 검토 결과와 대조한다."""
    keeps = {f"keep-{i}": keep for i, keep in enumerate(criteria.get("must_keep", []), 1)}
    return {"goal": criteria["goal"], **keeps}


def only_adds_tests(old, new):
    """확인할 테스트를 추가하는 것은 기준 강화로 보고 허용한다. 설정이나 다른 기준은 같아야 한다."""
    rest = [{**basis, "criteria": {**basis["criteria"], "tests": None}} for basis in (old, new)]
    return rest[0] == rest[1] and all(t in new["criteria"]["tests"] for t in old["criteria"]["tests"])


def load_rounds(directory):
    path = directory / "rounds.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def record(directory, rounds, entry):
    """같은 원인이 반복되면 멈추고 사람에게 넘긴다. 사람이 이유를 남기고 재개하면 다시 센다."""
    entry["time"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    if entry["verdict"] != PASS:
        since = max((i for i, r in enumerate(rounds) if r.get("reason")), default=0)
        recent = rounds[since:] if not entry.get("reason") else []
        same = 1 + sum(r["verdict"] != PASS and r["cause"] == entry["cause"] for r in recent)
        if same >= SAME_CAUSE_LIMIT:
            entry["stopped"] = True
            entry["next"] = f"사람 확인. 같은 원인으로 {same}번 통과하지 못했다."
    with open(directory / "rounds.jsonl", "a", encoding="utf-8") as file:
        file.write(json.dumps(entry, ensure_ascii=False) + "\n")
    show(entry)
    return EXIT[entry["verdict"]]


def show(entry):
    line = f"{entry['round']}회 {entry['stage']} {entry['change'][:8]} [{entry['verdict']}] {entry['cause']}"
    print(line)
    for test, runs in entry.get("runs", {}).items():
        print(f"  {test}")
        print(f"    수정 전: {', '.join(runs['before']) or '실행 안 함'}")
        print(f"    수정 후: {', '.join(runs['after']) or '실행 안 함'}")
    if "skipped" in entry:
        skipped = entry["skipped"]
        if skipped is None:
            print("  건너뛴 기존 테스트: 확인 안 함. verify.json에 skipped_pattern이 없다.")
        else:
            print(f"  건너뛴 기존 테스트 {len(skipped)}개: {', '.join(skipped)}" if skipped else "  건너뛴 기존 테스트: 없음")
    if entry.get("tests_changed"):
        print(f"  직전 회차 뒤에 바뀐 테스트: {', '.join(entry['tests_changed'])}")
    if entry.get("reason"):
        print(f"  기준 변경 또는 재개 이유: {entry['reason']}")
    for observation in entry.get("observations", []):
        print(f"  검토자의 관찰: {observation}")
    for scope in entry.get("not_checked", []):
        print(f"  검토자가 확인하지 못한 범위: {scope}")
    print(f"  다음: {entry['next']}")


def checkout(repo, commit, dest):
    """대상 저장소를 건드리지 않도록 별도 사본에서 실행한다."""
    subprocess.run(["git", "clone", "-q", "--shared", "--no-checkout", str(repo), str(dest)], check=True)
    git(dest, "checkout", "-q", "--detach", commit)


def revert(dest, base, files):
    existing = set(names(git(dest, "ls-tree", "-r", "-z", "--name-only", base)))
    for name in files:
        if name in existing:
            git(dest, "--literal-pathspecs", "checkout", "-q", base, "--", name)
        else:
            (dest / name).unlink()


def execute(command, cwd, timeout, log):
    with open(log, "wb") as file:
        process = subprocess.Popen(command, shell=True, cwd=cwd, stdout=file, stderr=subprocess.STDOUT,
                                   stdin=subprocess.DEVNULL, start_new_session=True)
        try:
            code = process.wait(timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            return None, ""
    return code, log.read_text(encoding="utf-8", errors="replace")


def classify_suite(code, output, config):
    if code is None:
        return "시간 초과"
    if not re.search(config["ran_pattern"], output):
        return "실행 안 됨"
    return "성공" if code == 0 else "다른 실패"


def skipped_tests(output, config):
    """건너뛴 테스트의 이름. 설정이 없으면 없다고 하지 않고 확인하지 않았다고 알린다."""
    if not config.get("skipped_pattern"):
        return None
    return [match.group(match.lastindex or 0) for match in re.finditer(config["skipped_pattern"], output)]


def classify(code, output, config, t):
    """종료 코드만 믿지 않는다. 지정한 테스트가 성공했다는 기록이 있어야 성공이다."""
    result = classify_suite(code, output, config)
    # 이름 일부만 같은 다른 테스트와 섞이지 않게 앞뒤를 끊는다.
    name = rf"(?<!\w){re.escape(t['test'])}(?!\w)"
    passed = re.search(config["passed_pattern"].replace("{test}", name), output)
    if result == "성공":
        return "성공" if passed else "성공 기록 없음"
    # 지정한 테스트가 성공했다면 실패한 것은 함께 실행된 다른 테스트다.
    if result == "다른 실패" and not passed and re.search(t["expected_failure"], output):
        return "기대한 실패"
    return result


def judge(before, after):
    """수정 전후 결과를 판정한다. (판정, 원인, 다음 행동)"""
    unusable = {"시간 초과", "실행 안 됨", "성공 기록 없음"}
    if "성공 기록 없음" in after:
        return (UNMEASURED, "지정한 테스트의 성공을 확인하지 못함",
                "로그에서 테스트를 건너뛰었거나 다른 테스트를 실행했는지 본다. 실행됐다면 passed_pattern을 고친다.")
    if unusable & set(after):
        return UNMEASURED, "수정 후 테스트를 실행하지 못함", "로그를 보고 환경, 테스트, 기준 중 원인을 고친다."
    if "기대한 실패" in after:
        return FAIL, "수정이 충분하지 않음", "구현을 고친다."
    if "다른 실패" in after:
        if set(before) <= unusable | {"다른 실패"}:
            return UNMEASURED, "수정 전후 모두 기대하지 않은 오류", "로그를 보고 환경, 테스트, 기준 중 원인을 고친다."
        return FAIL, "수정 후 다른 오류로 실패", "구현을 고친다."
    if set(before) == {"기대한 실패"}:
        return PASS, "테스트가 결함을 잡고 수정이 효과가 있음", "독립 검토를 받는다."
    if set(before) == {"성공"}:
        return FAIL, "테스트가 결함을 잡지 못함", "테스트를 고친다."
    if unusable & set(before):
        return UNMEASURED, "수정 전 테스트를 실행하지 못함", "로그를 보고 환경, 테스트, 기준 중 원인을 고친다."
    if len(set(before)) > 1:
        return UNMEASURED, "수정 전 결과가 일정하지 않음", "테스트가 결함을 항상 재현하게 고친다."
    return UNMEASURED, "수정 전 실패가 기대한 오류가 아님", "로그를 보고 환경, 테스트, 기준 중 원인을 고친다."


def make_packet(repo, task, base, entry, criteria):
    """검토자에게 줄 자료. 커밋 메시지와 구현 대화가 섞이지 않게 git 이력을 뺀다."""
    packet = Path(tempfile.mkdtemp(prefix="verify-review-"))
    for name, commit in (("before", base), ("after", entry["change"])):
        checkout(repo, commit, packet / name)
        shutil.rmtree(packet / name / ".git")
    (packet / "change.diff").write_text(git(repo, "diff", "--no-renames", base, entry["change"]), encoding="utf-8")
    shared = {"conditions": required_conditions(criteria), "tests": [t["test"] for t in criteria["tests"]]}
    (packet / "criteria.json").write_text(json.dumps(shared, ensure_ascii=False, indent=2), encoding="utf-8")
    (packet / "packet.json").write_text(
        json.dumps({"task": task, "round": entry["round"], "change": entry["change"]}), encoding="utf-8")
    shutil.copy(HERE / "review.md", packet)
    return packet


def init(args):
    directory = task_dir(args.repo, args.task)
    path = directory / "criteria.json"
    if not path.exists():
        directory.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(CRITERIA, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"기준 파일: {path}")
    load_config(args.repo)
    return 0


def check(args):
    directory = task_dir(args.repo, args.task)
    config = load_config(args.repo)
    criteria = load_criteria(directory)
    basis = {"criteria": criteria, "config": config}
    rounds = load_rounds(directory)
    if rounds and not args.reason:
        if rounds[-1].get("stopped"):
            raise Refused("멈춘 작업이다. 사람이 확인한 뒤 --reason에 재개 이유를 남긴다.")
        if not only_adds_tests(rounds[-1]["basis"], basis):
            raise Refused("기준이나 설정이 바뀌었다. 사람이 확인한 뒤 --reason에 바꾼 이유를 남긴다.")

    change = git(args.repo, "rev-parse", "--verify", f"{args.change}^{{commit}}").strip()
    base = git(args.repo, "merge-base", args.base, change).strip()
    changed = names(git(args.repo, "diff", "--name-only", "--no-renames", "-z", base, change))
    implementation = [name for name in changed if not matches(name, config["test_paths"])]
    forbidden = [name for name in changed if matches(name, config["forbidden_paths"])]
    number = len(rounds) + 1
    entry = {"round": number, "stage": "되돌리기", "base": base, "change": change, "basis": basis}
    if args.reason:
        entry["reason"] = args.reason
    if rounds:
        since = names(git(args.repo, "diff", "--name-only", "--no-renames", "-z", rounds[-1]["change"], change))
        entry["tests_changed"] = [name for name in since if matches(name, config["test_paths"])]
    if git(args.repo, "status", "--porcelain", "--untracked-files=no").strip():
        print("주의: 커밋하지 않은 변경은 검증에 포함되지 않는다.")

    def finish(verdict, cause, following):
        entry.update(verdict=verdict, cause=cause, next=following)
        return record(directory, rounds, entry)

    if forbidden:
        return finish(FAIL, "금지 영역을 변경함", f"다음 변경을 되돌린다: {', '.join(forbidden)}")
    if not implementation:
        return finish(UNMEASURED, "되돌릴 구현 변경이 없음", "기준 커밋과 test_paths 설정을 확인한다.")

    logs = directory / "logs" / str(number)
    logs.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="verify-run-"))
    try:
        entry["runs"] = {t["test"]: {"before": [], "after": []} for t in criteria["tests"]}
        for side in ("after", "before"):
            checkout(args.repo, change, work / side)
            if side == "before":
                revert(work / side, base, implementation)
            if config.get("setup_command"):
                code, _ = execute(config["setup_command"], work / side, config["timeout_seconds"],
                                  logs / f"{side}-setup.log")
                if code != 0:
                    return finish(UNMEASURED, "준비 명령이 실패함", f"환경을 고친다. 로그: {logs}")
            for order, t in enumerate(criteria["tests"], 1):
                command = config["test_command"].replace("{test}", shlex.quote(t["test"]))
                for index in range(criteria["runs"][side]):
                    code, output = execute(command, work / side, config["timeout_seconds"],
                                           logs / f"{side}-{order}-{index + 1}.log")
                    entry["runs"][t["test"]][side].append(classify(code, output, config, t))
        # 테스트마다 따로 판정하고 통과하지 못한 첫 결과를 쓴다. 하나가 잡았다고 나머지를 덮지 않는다.
        results = [judge(runs["before"], runs["after"]) for runs in entry["runs"].values()]
        verdict, cause, following = next((r for r in results if r[0] != PASS), results[0])
        if verdict == PASS:
            code, output = execute(config["suite_command"], work / "after", config["timeout_seconds"],
                                   logs / "suite.log")
            suite = classify_suite(code, output, config)
            if suite in ("성공", "다른 실패"):
                entry["skipped"] = skipped_tests(output, config)
            if suite == "다른 실패":
                verdict, cause, following = FAIL, "기존 테스트가 실패함", "구현을 고친다."
            elif suite != "성공":
                verdict, cause, following = UNMEASURED, f"기존 테스트: {suite}", "환경이나 설정을 고친다."
        if verdict == PASS:
            entry["packet"] = str(make_packet(args.repo, args.task, base, entry, criteria))
            following = f"독립 검토를 받는다. 검토 자료: {entry['packet']}"
        else:
            following += f" 로그: {logs}"
        return finish(verdict, cause, following)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def review(args):
    directory = task_dir(args.repo, args.task)
    basis = {"criteria": load_criteria(directory), "config": load_config(args.repo)}
    rounds = load_rounds(directory)
    last = rounds[-1] if rounds else {}
    if not last.get("packet"):
        raise Refused("되돌리기 검증을 통과한 직후에만 검토 결과를 기록할 수 있다.")
    if last["basis"] != basis:
        raise Refused("기준이나 설정이 바뀌었다. check부터 다시 실행한다.")
    packet = json.loads((args.packet / "packet.json").read_text(encoding="utf-8"))
    if packet != {"task": args.task, "round": last["round"], "change": last["change"]}:
        raise Refused("다른 작업이나 이전 회차의 검토 자료다. 마지막 check의 자료로 다시 검토한다.")
    path = args.packet / "review.json"
    if not path.exists():
        raise Refused(f"검토 결과가 없다: {path}")
    result = json.loads(path.read_text(encoding="utf-8"))
    findings = result.get("findings")
    if not result.get("checked") or not isinstance(findings, list):
        raise Refused("검토 결과에 확인한 범위(checked)와 지적 목록(findings)이 필요하다.")
    if not isinstance(result.get("observations"), list):
        raise Refused("검토 결과에 관찰 목록(observations)이 필요하다. 없으면 빈 배열로 둔다.")
    conditions = required_conditions(basis["criteria"])
    answers = {name: result.get("conditions", {}).get(name, {}) for name in conditions}
    for name, answer in answers.items():
        if answer.get("status") not in ("확인함", "확인 못함") or not answer.get("how"):
            raise Refused(f"필수 조건 {name}의 status(확인함, 확인 못함)와 how가 필요하다.")
    for finding in findings:
        if finding.get("status") not in ("재현됨", "재현 안 됨", "미확인"):
            raise Refused("지적의 status는 재현됨, 재현 안 됨, 미확인 중 하나다.")
        if finding["status"] != "미확인" and not (finding.get("repro") and finding.get("observed")):
            raise Refused("재현 여부를 판단한 지적에는 repro와 observed가 필요하다.")

    number = last["round"] + 1
    saved = directory / f"review-{number}.json"
    shutil.copy(path, saved)
    statuses = [finding["status"] for finding in findings]
    entry = {"round": number, "stage": "독립 검토", "base": last["base"], "change": last["change"],
             "basis": basis, "review": saved.name, "observations": result["observations"],
             "not_checked": result.get("not_checked", [])}
    unconfirmed = [name for name, answer in answers.items() if answer["status"] == "확인 못함"]
    if "재현됨" in statuses:
        entry.update(verdict=FAIL, cause="검토에서 결함이 재현됨", next=f"구현과 테스트를 고친다. 지적: {saved}")
    elif unconfirmed:
        missing = ", ".join(f"{conditions[name]} ({answers[name]['how']})" for name in unconfirmed)
        entry.update(verdict=UNMEASURED, cause="필수 조건을 확인하지 못함",
                     next=f"확인할 수 있게 고친 뒤 check부터 다시 하거나 사람에게 넘긴다. 조건: {missing}")
    elif "미확인" in statuses:
        entry.update(verdict=UNMEASURED, cause="확인하지 못한 지적이 남음",
                     next=f"지적을 재현하는 테스트를 추가하거나 사람에게 넘긴다. 지적: {saved}")
    else:
        entry.update(verdict=PASS, cause=f"재현된 결함 없음, 지적 {len(findings)}건",
                     next="사람이 설계와 남은 위험을 보고 최종 판단한다.")
    return record(directory, rounds, entry)


def status(args):
    rounds = load_rounds(task_dir(args.repo, args.task))
    for entry in rounds:
        show(entry)
    if not rounds:
        print("아직 실행한 회차가 없다.")
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, function in (("init", init), ("check", check), ("review", review), ("status", status)):
        command = commands.add_parser(name)
        command.set_defaults(function=function)
        command.add_argument("--repo", type=Path, default=Path.cwd())
        command.add_argument("--task", required=True)
        if name == "check":
            command.add_argument("--base", required=True)
            command.add_argument("--change", default="HEAD")
            command.add_argument("--reason")
        if name == "review":
            command.add_argument("--packet", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        args.repo = Path(git(args.repo, "rev-parse", "--show-toplevel").strip())
        return args.function(args)
    except (Refused, json.JSONDecodeError, re.error) as error:
        print(f"진행할 수 없음: {error}")
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
