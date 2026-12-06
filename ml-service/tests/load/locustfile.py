"""Locust version of tests/load/load_smoke.py.

    python -m tests.support.mock_server --port 8799 --farms 20   # terminal 1
    locust -f tests/load/locustfile.py --headless -u 20 -r 20 -t 60s \
           --host http://127.0.0.1:8799 --farm-ids <ids printed by terminal 1>

Never point --host at the deployed service with a real user's token: /predict
writes a predictions row per call (audit finding 4).
"""
import random

from locust import HttpUser, between, events, task

from tests.support.fakes import FARMER_A, bearer


@events.init_command_line_parser.add_listener
def _(parser):
    parser.add_argument("--farm-ids", default="", help="comma-separated farm ids")


class Farmer(HttpUser):
    wait_time = between(0.1, 0.5)

    def on_start(self):
        self.ids = [i for i in self.environment.parsed_options.farm_ids.split(",") if i]

    @task
    def predict(self):
        with self.client.get(f"/farms/{random.choice(self.ids)}/predict",
                             headers=bearer(FARMER_A), name="/farms/[id]/predict",
                             catch_response=True) as r:
            if r.status_code >= 500:
                r.failure(f"{r.status_code}")
