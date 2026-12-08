"""The deployment CLI and Dashboard contracts for the per-version model catalog."""

import unittest
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from evalve_backend.preflight import run_spec_hash
from fake_kitaru import FakeKitaru
from helpers import client
from memory_store import MemoryStore

OWNER = {"id": "version-owner", "name": "builder", "active": True}
TEAMMATE = {"id": "secret-owner", "name": "teammate", "active": True}
OWNER_HEADERS = {"Authorization": "Bearer builder"}
TEAMMATE_HEADERS = {"Authorization": "Bearer teammate"}
DASHBOARD = {"Cookie": "evalve_session=team", "X-CSRF-Token": "csrf"}
VERSION = UUID("690c52c4-1ba8-4594-9680-719f51875024")
OTHER_VERSION = UUID("bacfd73b-6823-48dc-a273-ec9da947e576")
SECRET = "dd375045-a6f3-431a-9f33-42629e5e0a0f"
OTHER_SECRET = "ce9ac425-ec26-41ca-baf8-40e5c10025c7"
REVISION = "2026-12-08T16:00:00Z"
CATALOG = f"/evalve/v1/agent-versions/{VERSION}/model-catalog"
VERSION_PATH = f"/api/v1/agent-versions/{VERSION}"
UNAVAILABLE = {"status": "unavailable", "provider": "openai", "reason": "ambiguous_binding"}
DISCOVERED = {
    "status": "discovered", "provider": "openai", "binding_id": SECRET, "credential_revision": REVISION,
    "models": [{"id": "gpt-4.1"}, {"id": "ft:gpt-4.1-mini:Team::ABC", "display_name": "Team fine-tune"}],
}


class TestModelCatalog(unittest.TestCase):
    def setUp(self):
        self.kitaru = FakeKitaru(authorization=OWNER_HEADERS["Authorization"], account=OWNER)
        self.kitaru.accounts[TEAMMATE_HEADERS["Authorization"]] = TEAMMATE
        self.kitaru.dashboard_sessions[(DASHBOARD["Cookie"], DASHBOARD["X-CSRF-Token"])] = TEAMMATE
        self.kitaru.dashboard_sessions[("evalve_session=owner", "csrf")] = OWNER
        self.version = {"id": str(VERSION), "owner_id": OWNER["id"], "run_spec": {"secret_ids": [SECRET]}}
        self.kitaru.agent_versions[str(VERSION)] = self.version
        self.kitaru.agent_versions[str(OTHER_VERSION)] = self.version | {"id": str(OTHER_VERSION)}
        self.kitaru.secrets[SECRET] = {
            "id": SECRET, "owner_id": TEAMMATE["id"], "updated": REVISION, "values": {"OPENAI_API_KEY": "team-key"},
        }
        self.store = MemoryStore()
        self.attempt_numbers = {}
        self.client = self.enterContext(client(self.kitaru, store=self.store))

    def attempt(self):
        path = CATALOG + f"/attempts/{uuid4()}"
        response = self.client.put(path, headers=OWNER_HEADERS)
        self.assertEqual(response.status_code, 200, response.text)
        reservation = response.json()
        self.attempt_numbers[path] = reservation["attempt_number"]
        return path, reservation

    def publish(self, path, body=DISCOVERED, headers=OWNER_HEADERS):
        body = {"attempt_number": self.attempt_numbers.get(path, 1)} | body
        if body["status"] == "discovered":
            body = {"run_spec_fingerprint": run_spec_hash(self.version)} | body
        return self.client.put(path + "/result", json=body, headers=headers)

    def read(self, headers=DASHBOARD):
        response = self.client.get(CATALOG, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        return response.json()

    def assert_blocked(self, status, reason):
        catalog = self.read()
        self.assertEqual((catalog["status"], catalog["reason"], catalog["models"]), (status, reason, []))
        self.assertTrue(catalog["message"])
        return catalog

    def test_the_version_owner_can_publish_a_teammates_binding_and_version_readers_see_only_public_metadata(self):
        self.assert_blocked("missing", "not_checked")
        path, attempt = self.attempt()
        self.assertEqual(self.publish(path).status_code, 204)
        self.assertEqual(self.read(), {
            "agent_version_id": str(VERSION), "status": "ready", "provider": "openai",
            "checked_at": attempt["started_at"], "expires_at": None, "reason": None, "message": None,
            "models": [DISCOVERED["models"][1], DISCOVERED["models"][0] | {"display_name": None}],
        })
        other = self.client.get(CATALOG.replace(str(VERSION), str(OTHER_VERSION)), headers=TEAMMATE_HEADERS)
        self.assertEqual(other.json()["status"], "missing")
        metadata_reads = self.kitaru.requests_to("GET", rf"/api/v1/secrets/{SECRET}")
        self.assertEqual(len(metadata_reads), 3)
        self.assertTrue(all(not request.url.query for request in metadata_reads))

    def test_discovered_model_ids_preserve_the_providers_punctuation(self):
        path, _ = self.attempt()
        ids = ["ft:gpt-4o-mini:my-org:custom_suffix:id", "gpt-example+2026"]
        discovered = DISCOVERED | {"models": [{"id": model_id} for model_id in ids]}
        self.assertEqual(self.publish(path, discovered).status_code, 204)
        self.assertEqual([model["id"] for model in self.read()["models"]], ids)

    def test_each_read_requires_live_access_and_publication_requires_the_owners_bearer_credential(self):
        self.assertEqual(self.client.get(CATALOG).status_code, 401)
        self.kitaru.fail("GET", VERSION_PATH, 403)
        self.assertEqual(self.client.get(CATALOG, headers=TEAMMATE_HEADERS).status_code, 403)
        self.kitaru.fail("GET", VERSION_PATH, 404)
        self.assertEqual(self.client.get(CATALOG, headers=TEAMMATE_HEADERS).status_code, 404)
        path = CATALOG + f"/attempts/{uuid4()}"
        self.assertEqual(self.client.put(path).status_code, 401)
        self.assertEqual(self.client.put(path, headers=TEAMMATE_HEADERS).status_code, 403)
        session = DASHBOARD | {"Cookie": "evalve_session=owner"}
        self.assertEqual(self.client.put(path, headers=session).status_code, 403)
        self.assertEqual(self.publish(path).status_code, 404)
        path, _ = self.attempt()
        self.assertEqual(self.publish(path, headers=TEAMMATE_HEADERS).status_code, 403)
        self.kitaru.fail("GET", rf"/api/v1/secrets/{SECRET}", 403)
        self.assertEqual(self.publish(path).status_code, 403)
        self.assertEqual(self.publish(path, DISCOVERED | {"binding_id": OTHER_SECRET}).status_code, 403)
        self.assert_blocked("missing", "not_checked")
        self.assertEqual(self.publish(path, UNAVAILABLE).status_code, 204)
        self.assert_blocked("unavailable", "ambiguous_binding")

    def test_a_pending_refresh_keeps_the_catalog_and_a_newer_failure_blocks_older_results(self):
        first, original = self.attempt()
        self.assertEqual(self.publish(first).status_code, 204)
        older, _ = self.attempt()
        newer, latest = self.attempt()
        self.assertEqual(self.read()["checked_at"], original["started_at"])
        self.assertEqual(self.client.put(newer, headers=OWNER_HEADERS).json(), latest)
        self.assertEqual(self.publish(newer, UNAVAILABLE).status_code, 204)
        self.assertEqual(self.publish(older).status_code, 409)
        self.assertEqual(self.publish(first).status_code, 204)
        self.assertEqual(self.assert_blocked("unavailable", "ambiguous_binding")["checked_at"], latest["started_at"])
        refresh, _ = self.attempt()
        self.assertEqual(self.publish(refresh, DISCOVERED | {"models": []}).status_code, 204)
        self.assert_blocked("empty", "no_compatible_models")

    def test_a_reservation_without_binding_metadata_can_only_report_unavailable_discovery(self):
        for status in (403, 503):
            with self.subTest(kitaru_status=status):
                self.kitaru.fail("GET", rf"/api/v1/secrets/{SECRET}", status)
                path, attempt = self.attempt()
                self.assertFalse(attempt["can_publish_models"])
                self.assertEqual(self.client.put(path, headers=OWNER_HEADERS).json(), attempt)
                rejected = self.publish(path)
                self.assertEqual(rejected.status_code, 409)
                self.assertIn("can only report unavailable discovery", rejected.json()["detail"])
                self.assertEqual(self.publish(path, UNAVAILABLE | {"reason": "binding_unreadable"}).status_code, 204)
                self.assert_blocked("unavailable", "binding_unreadable")
                retry, reservation = self.attempt()
                self.assertTrue(reservation["can_publish_models"])
                self.assertEqual(self.publish(retry).status_code, 204)

    def test_a_report_must_match_the_run_spec_and_revisions_at_the_start_of_discovery(self):
        path, _ = self.attempt()
        self.version["run_spec"]["command"] = "python updated.py"
        self.assertEqual(self.publish(path).status_code, 409)
        self.assertEqual(self.publish(path, UNAVAILABLE).status_code, 409)
        path, _ = self.attempt()
        self.kitaru.secrets[SECRET]["updated"] = "2026-12-08T17:00:00Z"
        self.assertEqual(self.publish(path).status_code, 409)
        path, _ = self.attempt()
        self.assertEqual(self.publish(path).status_code, 409)
        revised = DISCOVERED | {"credential_revision": "2026-12-08T09:00:00-08:00"}
        self.assertEqual(self.publish(path, revised).status_code, 204)
        self.assertEqual(self.publish(path, revised | {"credential_revision": "2026-12-08T17:00:00Z"}).status_code, 204)
        self.assertEqual(self.publish(path, UNAVAILABLE).status_code, 409)

    def test_a_replay_secret_that_disappears_after_reservation_is_a_binding_conflict(self):
        initial, _ = self.attempt()
        self.assertEqual(self.publish(initial).status_code, 204)
        refresh, reservation = self.attempt()
        self.assertTrue(reservation["can_publish_models"])
        del self.kitaru.secrets[SECRET]
        response = self.publish(refresh)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"detail": "An attached replay secret is missing. Start discovery again."})
        self.assert_blocked("stale", "binding_changed")

    def test_restoring_secret_order_does_not_accept_a_result_checked_with_a_different_binding(self):
        attached_secrets = self.version["run_spec"]["secret_ids"]
        attached_secrets.append(OTHER_SECRET)
        self.kitaru.secrets[OTHER_SECRET] = {
            "id": OTHER_SECRET, "updated": REVISION, "values": {"OPENAI_API_KEY": "other-team-key"},
        }
        initial, _ = self.attempt()
        self.assertEqual(self.publish(initial, DISCOVERED | {"binding_id": OTHER_SECRET}).status_code, 204)
        saved = self.read()
        refresh, reservation = self.attempt()
        attached_secrets.reverse()
        checked = DISCOVERED | {
            "run_spec_fingerprint": run_spec_hash(self.version),
            "binding_id": attached_secrets[-1],
            "models": [{"id": "gpt-4o"}],
        }
        attached_secrets.reverse()
        self.assertEqual(reservation["run_spec_fingerprint"], run_spec_hash(self.version))
        self.assertNotEqual(checked["binding_id"], attached_secrets[-1])
        response = self.publish(refresh, checked)
        self.assertEqual(response.status_code, 409, response.text)
        self.assertEqual(response.json(), {"detail": "Discovery used a different run spec. Start discovery again."})
        self.assertEqual(self.read(), saved)

    def test_a_read_hides_ids_when_an_attached_secret_or_the_run_spec_changes(self):
        self.version["run_spec"]["secret_ids"].append(OTHER_SECRET)
        self.kitaru.secrets[OTHER_SECRET] = {"id": OTHER_SECRET, "updated": REVISION}
        path, _ = self.attempt()
        self.assertEqual(self.publish(path).status_code, 204)
        self.kitaru.fail("GET", rf"/api/v1/secrets/{SECRET}", 503)
        self.assert_blocked("unavailable", "binding_verification_unavailable")
        self.kitaru.secrets[OTHER_SECRET]["updated"] = "2026-12-08T17:00:00Z"
        self.assert_blocked("stale", "binding_changed")
        path, _ = self.attempt()
        self.assertEqual(self.publish(path).status_code, 204)
        self.version["run_spec"]["secret_ids"].reverse()
        self.assert_blocked("stale", "run_spec_changed")

    def test_a_catalog_without_a_revision_expires_from_the_original_attempt_even_after_retry(self):
        del self.kitaru.secrets[SECRET]["updated"]
        request_id = uuid4()
        started_at = datetime.now(timezone.utc) - timedelta(hours=24)
        reservation = self.store.begin_model_catalog_attempt(
            VERSION, request_id, OWNER["id"], self.attempt()[1]["run_spec_fingerprint"], {SECRET: None}, started_at,
        )
        body = DISCOVERED | {"credential_revision": None}
        path = CATALOG + f"/attempts/{reservation['request_id']}"
        self.attempt_numbers[path] = reservation["number"]
        self.assertEqual(self.publish(path, body).status_code, 204)
        self.assertEqual(self.publish(path, body).status_code, 204)
        catalog = self.assert_blocked("stale", "expired")
        self.assertEqual(datetime.fromisoformat(catalog["expires_at"]), started_at + timedelta(hours=24))
        fresh, _ = self.attempt()
        self.assertEqual(self.publish(fresh, body).status_code, 204)
        self.assertEqual(self.read()["status"], "ready")

    def test_publisher_validation_omits_credential_fields_and_rejects_duplicate_ids(self):
        path, _ = self.attempt()
        for body in (
            UNAVAILABLE | {"credential": "provider-secret"},
            DISCOVERED | {"models": [{"id": "gpt-4.1"}, {"id": "gpt-4.1"}]},
        ):
            with self.subTest(body=body):
                response = self.publish(path, body)
                self.assertEqual(response.status_code, 422)
                self.assertEqual(response.json(), {"detail": "Invalid model catalog request."})
        self.assert_blocked("missing", "not_checked")

    def test_a_successful_report_requires_a_run_spec_fingerprint(self):
        path, reservation = self.attempt()
        body = DISCOVERED | {"attempt_number": reservation["attempt_number"]}
        response = self.client.put(path + "/result", json=body, headers=OWNER_HEADERS)
        self.assertEqual(response.status_code, 422)
        self.assertEqual(self.publish(path, DISCOVERED | {"run_spec_fingerprint": "invalid"}).status_code, 422)
        self.assert_blocked("missing", "not_checked")

    def test_a_delayed_result_cannot_publish_to_a_reused_request_uuid(self):
        request_id = uuid4()
        path = CATALOG + f"/attempts/{request_id}"
        old = self.store.begin_model_catalog_attempt(
            VERSION, request_id, OWNER["id"], run_spec_hash(self.version), {SECRET: "2026-12-08T16:00:00+00:00"},
            datetime.now(timezone.utc) - timedelta(days=8),
        )
        self.assertEqual(self.client.put(path, headers=OWNER_HEADERS).status_code, 409)
        self.assertEqual(self.publish(path, DISCOVERED | {"attempt_number": old["number"]}).status_code, 404)
        self.attempt()
        replacement = self.client.put(path, headers=OWNER_HEADERS)
        self.assertEqual(replacement.status_code, 200)
        self.assertGreater(replacement.json()["attempt_number"], old["number"])
        delayed = self.publish(path, DISCOVERED | {"attempt_number": old["number"]})
        self.assertEqual(delayed.status_code, 404)
        self.assert_blocked("missing", "not_checked")
        current = self.publish(path, DISCOVERED | {"attempt_number": replacement.json()["attempt_number"]})
        self.assertEqual(current.status_code, 204)
        self.assertEqual(self.read()["status"], "ready")

    def test_malformed_publication_requires_the_version_owners_bearer_credential(self):
        path, _ = self.attempt()
        for payload in (b'{"broken":', b'{"non_utf8":"\xff"}', b"{}"):
            for headers, status in (
                ({}, 401), (TEAMMATE_HEADERS, 403), (DASHBOARD | {"Cookie": "evalve_session=owner"}, 403),
                (OWNER_HEADERS, 422),
            ):
                with self.subTest(payload=payload, headers=headers):
                    response = self.client.put(
                        path + "/result", content=payload, headers=headers | {"Content-Type": "application/json"},
                    )
                    self.assertEqual(response.status_code, status, response.text)
                    if status == 422:
                        self.assertEqual(response.json(), {"detail": "Invalid model catalog request."})
        self.assert_blocked("missing", "not_checked")

    def test_the_api_contract_advertises_session_reads_and_bearer_publication(self):
        paths = self.client.get("/evalve/openapi.json").json()["paths"]
        catalog = "/evalve/v1/agent-versions/{agent_version_id}/model-catalog"
        self.assertEqual(paths[catalog]["get"]["security"],
                         [{"HTTPBearer": []}, {"SessionCookie": [], "CsrfToken": []}])
        for path in ("/attempts/{request_id}", "/attempts/{request_id}/result"):
            self.assertEqual(paths[catalog + path]["put"]["security"], [{"HTTPBearer": []}])
