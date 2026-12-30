from datetime import datetime, timezone
from uuid import uuid4

import pytest

from orca_server.main import create_app


def test_poll_requires_valid_agent_registration(migrated, api_client):
    with api_client(create_app(migrated)) as client:
        payload = {
            "installation_id": str(uuid4()), "agent_version": "0.1.0",
            "configured_cores": 2, "configured_memory_mib": 4096,
            "observed_at": datetime.now(timezone.utc).isoformat(),
            "boot_id": str(uuid4()), "ready_for_assignment": True,
        }
        assert client.post("/api/v1/agent/poll", json=payload, headers={"Authorization": "Bearer wrong"}).status_code == 401
        headers = {"Authorization": "Bearer token-one"}
        result = client.post("/api/v1/agent/poll", json=payload, headers=headers)
        assert result.status_code == 200, result.text
        assert not result.json().get("assignment")
        assert client.post("/api/v1/agent/poll", json=payload, headers=headers).json()["computer_id"] == result.json()["computer_id"]
        assert client.post("/api/v1/agent/poll", json={**payload, "installation_id": str(uuid4())}, headers=headers).status_code == 409


@pytest.mark.parametrize("fixture,outcome", [("converged.out", "succeeded"), ("unconverged.out", "failed")])
@pytest.mark.parametrize("filesystem", [pytest.param(False, marks=pytest.mark.legacy_storage), True])
def test_full_attempt_and_inventory_replay(migrated, api_client, monkeypatch, fixture, outcome, filesystem):
    from hashlib import sha256
    from pathlib import Path

    from orca_server.files.manifests import canonical_digest, result_descriptor
    from test_draft_contract import authenticated, begin, chunk, create_draft

    if filesystem:
        folder = migrated.server.file_root / "projects/Study/Calculation"
        folder.mkdir(parents=True)
        (folder / "main.inp").touch()
    with api_client(create_app(migrated)) as client:
        browser = authenticated(client)
        job = client.get("/api/v1/jobs").json()["items"][0] if filesystem else create_draft(client, browser, legacy=True)
        input_data = b"! HF STO-3G TightSCF SOSCF SP\n"
        if fixture == "unconverged.out":
            input_data += b"%scf\n  MaxIter 2\nend\n"
        input_data += b"\n* xyz 0 1\nO 0.0000 0.0000 0.0000\nH 0.9500 0.0000 0.0000\nH -0.3000 1.0000 0.0000\n*\n"
        transfer = begin(client, browser, job, "main.inp", input_data)
        assert chunk(client, browser, transfer, input_data, 0).status_code == 200
        completed = client.post(transfer + "/complete", headers=browser, json={"revision": job["revision"]}).json()
        node = client.get("/api/v1/computers").json()[0]
        base = f"/api/v1/jobs/{job['id']}"
        patched = client.patch(base + "/draft", headers=browser, json={
            "revision": completed["revision"], "main_input_path": "main.inp", "computer_id": node["id"],
        }).json()
        assert client.post(base + "/submit", headers=browser, json={"revision": patched["revision"], "computer_id": node["id"]}).status_code == 200

        install = str(uuid4())
        auth = {"Authorization": "Bearer token-one", "X-Agent-Installation": install}
        payload = {
            "installation_id": install, "agent_version": "0.1.0", "configured_cores": 2, "configured_memory_mib": 4096,
            "observed_at": datetime.now(timezone.utc).isoformat(), "boot_id": str(uuid4()), "ready_for_assignment": True,
        }
        poll = client.post("/api/v1/agent/poll", headers=auth, json=payload)
        assert poll.status_code == 200, poll.text
        assigned = poll.json()["assignment"]
        attempt_id = assigned["attempt_id"]
        assert client.post("/api/v1/agent/poll", headers=auth, json=payload).json()["assignment"] == assigned
        attempt = f"/api/v1/agent/attempts/{attempt_id}"
        manifest = client.get(attempt + "/input-manifest", headers=auth).json()
        assert canonical_digest({key: manifest[key] for key in ("manifest_id", "main_input_path", "entries")}) == manifest["digest"]
        source = manifest["entries"][0]
        assert client.get(attempt + "/input-files/" + source["entry_id"], headers=auth).content == input_data
        assert client.get(attempt + "/input-files/" + source["entry_id"], headers={**auth, "Range": "bytes=5-"}).content == input_data[5:]
        other_install = str(uuid4())
        other_auth = {"Authorization": "Bearer token-two", "X-Agent-Installation": other_install}
        assert client.post("/api/v1/agent/poll", headers=other_auth, json={**payload, "installation_id": other_install, "ready_for_assignment": False}).status_code == 200
        assert client.get(attempt + "/input-manifest", headers=other_auth).status_code == 403
        accept = {"manifest_id": manifest["manifest_id"], "digest": manifest["digest"]}
        assert client.post(attempt + "/accept", headers=auth, json=accept).status_code == 200
        assert client.post(attempt + "/accept", headers=auth, json=accept).json()["state"] == "preparing"
        executed = input_data + b"%maxcore 1536\n%pal nprocs 2 end\n"
        authorization = {"manifest_digest": manifest["digest"], "executed_input_sha256": sha256(executed).hexdigest(),
                         "orca_version": "6.1.1", "nprocs": 2, "memory_budget_mib": 4096, "maxcore_mib": 1536}
        allowed = client.post(attempt + "/authorize-launch", headers=auth, json=authorization)
        assert allowed.status_code == 200, allowed.text
        assert client.post(attempt + "/authorize-launch", headers=auth, json=authorization).json() == allowed.json()
        assert client.post(attempt + "/authorize-launch", headers=auth, json={**authorization, "nprocs": 3}).status_code == 409

        def send(seq, kind, body, observed=None):
            return client.post(attempt + "/events", headers=auth, json={
                "seq": seq, "kind": kind, "payload": body, "observed_at": observed or datetime.now(timezone.utc).isoformat()
            })

        assert send(1, "started", {"authorization_id": allowed.json()["authorization_id"], "boot_id": payload["boot_id"]}).status_code == 200
        assert send(2, "terminal", {"reason": "exited", "exit_code": 0, "no_active_process": True}).status_code == 200
        stdout = (Path(__file__).resolve().parents[3] / "tests/fixtures/orca/scf" / fixture).read_bytes()
        stderr = b""
        result_files = [
            ("work_file", "main.inp", executed), ("executed_input", "main.inp", executed),
            ("stdout", "stdout.log", stdout), ("stderr", "stderr.log", stderr),
        ]
        entries = [{"client_transfer_id": str(uuid4()), "kind": kind, "relative_path": path,
                    "size_bytes": len(data), "sha256": sha256(data).hexdigest()} for kind, path, data in result_files]
        digest = canonical_digest(result_descriptor(entries, []))
        inventory = {"manifest_digest": digest, "entries": entries, "diagnostics": []}
        assert client.post(attempt + "/result-manifest", headers=auth, json=inventory).status_code == 409
        observed = datetime.now(timezone.utc).isoformat()
        assert send(3, "inventory_complete", {"manifest_digest": digest}, observed).status_code == 200
        declared = client.post(attempt + "/result-manifest", headers=auth, json=inventory)
        assert declared.status_code == 201, declared.text
        final = {"manifest_id": declared.json()["manifest_id"], "manifest_digest": digest, "terminal_event_seq": 2}
        assert client.post(attempt + "/finalize", headers=auth, json=final).status_code == 409
        transfers = {row["client_transfer_id"]: row["transfer_id"] for row in declared.json()["transfers"]}
        for entry, (kind, _, data) in zip(entries, result_files):
            if kind in ("stdout", "stderr"):
                url = attempt + f"/logs/{kind}"
                if data:
                    assert chunk(client, auth, url, data, 0).status_code == 200
                assert client.post(url + "/seal", headers=auth, json={"size_bytes": len(data), "sha256": entry["sha256"]}).status_code == 200
            else:
                url = attempt + "/transfers/" + transfers[entry["client_transfer_id"]]
                status = client.get(url, headers=auth)
                assert status.status_code == 200 and status.json()["committed_offset"] == 0
                assert chunk(client, auth, url, data, 0).status_code == 200
                assert client.post(url + "/complete", headers=auth).status_code == 200
        assert send(4, "agent_problem", {"code": "inventory_incomplete", "message": "Injected read failure"}).status_code == 200
        assert send(3, "inventory_complete", {"manifest_digest": digest}, observed).status_code == 200
        assert client.post(attempt + "/finalize", headers=auth, json=final).status_code == 409
        assert send(5, "inventory_complete", {"manifest_digest": digest}).status_code == 200
        if filesystem:
            from orca_server.files.metadata import AttemptRecord, read_record
            from orca_server.jobs import tree_agent

            def unavailable(*_args):
                raise OSError("Database acknowledgment interrupted after writing the attempt")

            with monkeypatch.context() as interrupted:
                interrupted.setattr(tree_agent, "acknowledge_result", unavailable)
                assert client.post(attempt + "/finalize", headers=auth, json=final).status_code == 503
            stored = read_record(migrated.server.file_root, "projects/Study/Calculation/attempts/001/.orca-attempt.json",
                                 AttemptRecord)
            assert stored.receipt["outcome"] == outcome
            assert [event.seq for event in stored.events] == [1, 2, 3, 4, 5]
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            receipts = list(pool.map(lambda _: client.post(attempt + "/finalize", headers=auth, json=final), range(2)))
        assert all(receipt.status_code == 200 for receipt in receipts), [receipt.text for receipt in receipts]
        assert receipts[0].json() == receipts[1].json()
        result = receipts[0].json()
        assert result["outcome"] == outcome
        assert canonical_digest({key: value for key, value in result.items() if key != "receipt_digest"}) == result["receipt_digest"]
        assert client.get(attempt + "/receipt", headers=auth).json() == result
        assert client.post(attempt + "/finalize", headers=auth, json=final).json() == result
        assert client.get(base).json()["state"] == outcome
        if filesystem:
            assert (folder / "attempts/001/executed/main.inp").read_bytes() == executed
            assert (folder / "attempts/001/logs/stdout.log").read_bytes() == stdout
        files = client.get(f"/api/v1/attempts/{attempt_id}/files").json()
        executed_entry = files["executed_input_entry"]
        assert client.get(f"/api/v1/attempts/{attempt_id}/files/{executed_entry['id']}").content == executed
        progress_url = f"/api/v1/attempts/{attempt_id}/progress"
        progress = client.get(progress_url).json()
        assert progress["final"]
        evaluation, = progress["tree"]["children"]
        scf, = evaluation["children"]
        assert progress["block"]["id"] == evaluation["id"]
        assert progress["block"]["charts"] == []
        success = outcome == "succeeded"
        assert result["technical_status"] == outcome
        assert progress["block"]["facts"].get("Энергия (Eh)") == (-74.958498349527 if success else None)
        block = client.get(progress_url, params={"node_id": scf["id"]}).json()["block"]
        assert block["charts"][0]["series"][0]["data"][-1] == (
            [10, -74.95849834924326] if success else [2, -74.9155911854512]
        )
        assert [check["status"] for check in block["checks"]] == ["pass" if success else "fail"]
