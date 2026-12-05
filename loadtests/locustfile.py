"""Load test: a realistic mix of what signed-in people do in NexusAI.

Run against a local stack (rate limits off, offline AI providers), for example:

    NEXUS_RATE_LIMIT_ENABLED=false uvicorn app.asgi:app --workers 2
    python -m app.worker
    locust -f loadtests/locustfile.py --host http://localhost:8000 \
        --headless -u 50 -r 10 -t 2m --csv loadtests/results/run

The test creates its own organization, users and documents at start, so it never touches
real data. Results are in docs/performance.md.
"""

import random
import secrets
import time

import httpx
from locust import HttpUser, between, events, task

API = "/api/v1"
PASSWORD = "Load-Test-Passphrase-2026"
USERS = 20
QUESTIONS = [
    "How many days of annual leave do employees get?",
    "What is the remote work policy?",
    "How do I reset the VPN?",
    "Who approves travel expenses?",
    "What is the parking policy on Mars?",  # unanswerable on purpose
]
DOCUMENTS = {
    "leave-policy.txt": "Employees get 20 days of annual leave. Unused leave carries over up to 5 days.",
    "remote-work.txt": "Employees may work from home on Fridays. Managers approve other remote days.",
    "it-runbook.txt": "To reset the VPN, open the client, sign out, and sign in with your SSO account.",
    "travel.txt": "Travel expenses are approved by the employee's manager and paid within 10 days.",
}
_accounts: list[str] = []


@events.test_start.add_listener
def seed(environment, **_kwargs):
    """One organization, an admin, USERS employees and a few documents."""
    run = secrets.token_hex(3)
    with httpx.Client(base_url=environment.host, timeout=30) as client:
        admin = client.post(
            f"{API}/auth/register",
            json={
                "organization_name": f"Load Test {run}",
                "full_name": "Load Admin",
                "email": f"admin-{run}@loadtest.example",
                "password": PASSWORD,
            },
        )
        admin.raise_for_status()
        headers = {"Authorization": f"Bearer {admin.json()['access_token']}"}
        for name, text in DOCUMENTS.items():
            client.post(
                f"{API}/documents", headers=headers, files={"file": (name, text.encode())}
            ).raise_for_status()
        for n in range(USERS):
            email = f"user{n}-{run}@loadtest.example"
            role = "manager" if n % 5 == 0 else "employee"
            client.post(
                f"{API}/users",
                headers=headers,
                json={"email": email, "full_name": f"User {n}", "password": PASSWORD, "role": role},
            ).raise_for_status()
            _accounts.append(email)
        # Let the worker index the documents before traffic starts.
        for _ in range(60):
            items = client.get(f"{API}/documents", headers=headers).json()["items"]
            if all(d["status"] == "ready" for d in items):
                break
            time.sleep(1)


class Employee(HttpUser):
    wait_time = between(1, 3)

    def on_start(self) -> None:
        self.email = random.choice(_accounts)
        response = self.client.post(
            f"{API}/auth/login", json={"email": self.email, "password": PASSWORD}, name="login"
        )
        self.headers = {"Authorization": f"Bearer {response.json()['access_token']}"}

    @task(4)
    def list_documents(self) -> None:
        self.client.get(f"{API}/documents", headers=self.headers, name="documents")

    @task(3)
    def search(self) -> None:
        self.client.post(
            f"{API}/search",
            headers=self.headers,
            json={"query": random.choice(QUESTIONS)},
            name="search",
        )

    @task(2)
    def ask(self) -> None:
        self.client.post(
            f"{API}/chat/ask",
            headers=self.headers,
            json={"question": random.choice(QUESTIONS)},
            name="chat/ask",
        )

    @task(2)
    def me(self) -> None:
        self.client.get(f"{API}/auth/me", headers=self.headers, name="me")

    @task(1)
    def observability(self) -> None:
        # Employees get 403 here; only count managers' calls as the real workload.
        with self.client.get(
            f"{API}/observability/summary?days=7",
            headers=self.headers,
            name="observability",
            catch_response=True,
        ) as response:
            if response.status_code in (200, 403):
                response.success()
