import json
import os
import ssl
import subprocess
import sys
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
sys.path[:0] = [os.path.join(ROOT, "library"), os.path.dirname(__file__)]
# Ansible normally puts module_utils on this path.
import ansible.module_utils  # noqa: E402
ansible.module_utils.__path__.append(os.path.join(ROOT, "module_utils"))
import ldev_check as c  # noqa: E402
from ansible.module_utils import vsp360_client  # noqa: E402
from fake_vsp360 import TIME, FakeAnalytics  # noqa: E402

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
# Minutes ago. The last hour checked ends 10 minutes ago, because the newest samples are still being written.
RECENT = lambda ago: ago < 70  # noqa: E731
DAILY = lambda ago: ago < 70 or 300 <= ago < 600  # noqa: E731


class Api(vsp360_client.Analytics):
    def __init__(self, fake):
        self.fake = fake

    def query(self, mql, start, end):
        found = self.fake.answer(mql, start, end)
        if found is None:
            raise vsp360_client.QueryFailed("HTTP 500")
        return found


def check(limits=None, **fake):
    api = Api(FakeAnalytics(NOW, **fake))
    result = c.Check(api, ["50001", "50002"], c.read_limits(limits or {}), NOW, timedelta(hours=25)).run()
    result["report"], result["queries"] = c.render(result, NOW), api.fake.queries
    return result


def verdicts(result):
    return [(v["volume"], v["verdict"]) for v in result["volumes"]]


def test_healthy_arrays_need_only_two_queries():
    r = check()
    assert r["volumes"] == [] and r["complete"] and len(r["queries"]) == 2
    assert r["arrays"]["50001"]["verdicts"]["ok"] == 2 and "No slow volumes" in r["report"]


@pytest.mark.parametrize("slow,expected", [
    (DAILY, "confirmed"), (RECENT, "watch"), (lambda ago: 12 <= ago < 18, None), (lambda ago: 300 <= ago < 900, None)])
def test_slow_now_and_earlier(slow, expected):
    assert verdicts(check(slow=slow)) == ([("50001-00:00:50", expected)] if expected else [])


def test_limit_is_adjustable():
    assert verdicts(check(slow=DAILY, limits={"response_ms": 9})) == []
    assert verdicts(check(slow=DAILY, limits={"response_ms": 7.5}))


def test_quiet_volumes_are_ignored():
    assert verdicts(check(slow=DAILY, limits={"min_iops": 6000})) == []


def test_missing_history_is_not_a_verdict():
    r = check(slow=DAILY, gap=lambda ago: ago > 700)
    assert verdicts(r) == [("50001-00:00:50", "incomplete")]


def test_missing_last_hour_is_unknown():
    r = check(gap=lambda ago: ago < 70)
    assert r["arrays"]["50001"]["verdicts"]["unknown"] == 1 and r["arrays"]["50002"]["verdicts"]["unknown"] == 0


def test_old_data_makes_the_check_incomplete():
    r = check(slow=DAILY, age=90)
    assert not r["complete"] and r["volumes"] == [] and r["arrays"]["50001"]["verdicts"]["ok"] == 0
    assert "incomplete" in r["report"] and "90 minutes old" in r["report"]


@pytest.mark.parametrize("busy,upper,migration,words", [
    ({"1-2": 70}, None, "may help", "pool is busy"),
    ({"0": 45}, None, "may help", "Cache"),
    ({"MPU-010": 80}, None, "will not help", "quieter processor"),
    ({"MPU-010": 80, "MPU-020": 75}, None, "may help", "Every processor"),
    ({"CL1-B": 60}, None, "will not help", "other ports"),
    ({"1-2": 70}, 5000, "will not help", "IOPS limit"),
    ({}, None, "will not help", "host and the SAN")])
def test_cause(busy, upper, migration, words):
    cause = check(slow=DAILY, busy=busy, upper=upper)["volumes"][0]["cause"]
    assert cause["migration"] == migration and words in cause["action"] and cause["no_data"] == []


def test_missing_load_data_is_not_called_idle():
    r = check(slow=DAILY, broken="raidPG")
    assert r["volumes"][0]["cause"]["migration"] == "unknown" and not r["complete"]


def test_large_windows_are_split_without_a_warning():
    r = check(slow=DAILY, refuse_over=timedelta(hours=3))
    assert verdicts(r) == [("50001-00:00:50", "confirmed")] and r["complete"]


def test_usual_response_time_and_label_are_shown():
    r = check(slow=DAILY)
    assert r["volumes"][0]["usual_p95_ms"] == 0.2 and "ESXi\\|store" in r["report"]


def test_obstacles():
    volumes = {"1-00:00:78": {"label": "a", "ports": ["CL1-A"]}, "2-00:00:78": {"virtual_serial": "1", "virtual_id": "00:00:78", "label": "JNL_1"}}
    first, second = (c.obstacles(n, volumes, [{"1-00:00:78"}]) for n in volumes)
    assert "snapshots" in first[0] and "2-00:00:78 carries" in first[1] and len(first) == 2
    assert "identity of array 1" in second[0] and "journal" in second[1] and "no host port" in second[2]


@pytest.mark.parametrize("bad", [{"respones_ms": 3}, {"response_ms": "fast"}, {"response_ms": 0}, {"slow_samples_per_hour": 11}, {"response_ms": "nan"}])
def test_bad_limits_are_refused(bad):
    with pytest.raises(ValueError):
        c.read_limits(bad)


@pytest.fixture
def server(tmp_path):
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost", "-addext",
                    "subjectAltName=DNS:localhost", "-keyout", str(tmp_path / "k"), "-out", str(tmp_path / "c")], check=True, capture_output=True)
    state = {"fake": None}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            if self.path.endswith("/token"):
                reply = {"access_token": "t"} if parse_qs(body).get("client_secret") == ["s3cret-value"] else None
            else:
                assert parse_qs(urlparse(self.path).query)["processSync"] == ["true"]
                q = json.loads(body)
                start, end = (datetime.strptime(q[k], TIME).replace(tzinfo=timezone.utc) for k in ("startTime", "endTime"))
                reply = {"status": {"hasErrors": False}, "result": state["fake"].answer(q["query"], start, end)}
            self.send_response(200 if reply else 401)
            self.end_headers()
            self.wfile.write(json.dumps(reply or {}).encode())

        def log_message(self, *args):
            pass

    httpd = HTTPServer(("localhost", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(str(tmp_path / "c"), str(tmp_path / "k"))
    httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    state.update(url="https://localhost:%d" % httpd.server_port, ca=str(tmp_path / "c"), reports=str(tmp_path / "reports"))
    yield state
    httpd.shutdown()


def play(server, **extra):
    values = dict(vsp360_url=server["url"], vsp360_ca_path=server["ca"], ldev_report_dir=server["reports"],
                  vault_vsp360_client_id="id", vault_vsp360_client_secret="s3cret-value", **extra)
    env = dict(os.environ, NO_PROXY="localhost", no_proxy="localhost", ANSIBLE_CONFIG=os.path.join(ROOT, "ansible.cfg"))
    run = subprocess.run(["ansible-playbook", "playbooks/check.yml", "-v", "-e", json.dumps(values)], cwd=ROOT, env=env, capture_output=True, text=True)
    return run.returncode, run.stdout + run.stderr


def saved(server):
    files = sorted(os.listdir(server["reports"]))
    assert [f.rsplit(".", 1)[1] for f in files] == ["json", "md"]
    with open(os.path.join(server["reports"], files[0])) as f:
        return json.load(f)


def test_playbook_writes_the_report(server):
    server["fake"] = FakeAnalytics(datetime.now(timezone.utc), slow=DAILY, busy={"1-2": 70})
    code, out = play(server)
    assert code == 0, out
    assert verdicts(saved(server)) == [("50001-00:00:50", "confirmed")] and "s3cret-value" not in out
    # The limit can be changed for one run, as an Automation Platform survey does.
    for name in os.listdir(server["reports"]):
        os.remove(os.path.join(server["reports"], name))
    code, out = play(server, ldev_response_limit_ms="9")
    assert code == 0 and verdicts(saved(server)) == [], out


def test_playbook_fails_after_reporting_old_data(server):
    server["fake"] = FakeAnalytics(datetime.now(timezone.utc), age=120)
    code, out = play(server)
    assert code != 0 and "The check is incomplete" in out and saved(server)["complete"] is False
