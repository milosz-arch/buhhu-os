import json
import os
import subprocess
import sys


def command(database_url, *args):
    result = subprocess.run([sys.executable, "-m", "buhhu", *map(str, args)],
                            env=os.environ | {"DATABASE_URL": database_url, "BUHHU_OWNER_ID": "buhhu"},
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_bd_journey_and_audit_survive_new_processes(database_url):
    result = command(database_url, "bd", "demo")
    assert result["synthetic"] is True and result["real_email_transmitted"] is False
    journey = result["journeys"][0]
    assert all(journey["checks"].values())
    first = command(database_url, "bd", "company", journey["company_id"])
    assert command(database_url, "bd", "company", journey["company_id"]) == first
    assert first["status"] == "client" and len(first["clients"]) == 1
    receipt = command(database_url, "bd", "send", journey["message"]["message_id"], "--version", 1, "--event-id", "new-process-replay")
    assert receipt == journey["simulated_receipt"]
    assert command(database_url, "bd", "company", journey["company_id"]) == first
    task_id = journey["operations_client"]["intake_task_id"]
    task = command(database_url, "show", task_id)
    assert task["department_id"] == "recruitment-operations"
    assert task["result"]["recruitment_active"] is False
    history = command(database_url, "history", task_id)
    assert history == command(database_url, "history", task_id)
    assert [event["kind"] for event in history] == ["task_created", "task_assigned", "execution_started", "result_submitted"]


def test_durable_dispatch_rehearsal_survives_new_cli_process(database_url):
    result = command(database_url, 'bd', 'dispatch-rehearsal', 'demo')
    assert result['synthetic'] is True and result['real_email_transmitted'] is False
    assert result['states'] == ['prepared', 'simulated_accepted', 'simulated_sent']
    assert result['attempts'] == 1 and result['duplicate_submit_blocked']
    assert result['company_status'] == 'engaged' and result['reply_task_id']
    status = command(database_url, 'bd', 'dispatch-rehearsal', 'status', result['message_id'], '--version', 1)
    assert status['status'] == 'simulated_sent' and status['attempts'] == 1
    assert command(database_url, 'bd', 'dispatch-rehearsal', 'run', result['message_id'], '--version', 1) == status
