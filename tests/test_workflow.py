import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from orderdesk.__main__ import Server
from orderdesk.intake import LLMExtractor, ModelError, ROOT, assess, grounded, line, make_mail, parse_eml
from orderdesk.store import Conflict, Desk


SENDER = "orders@nordline.example"


class WorkflowTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.desk = Desk(Path(directory.name) / "inbox.sqlite3")

    def ingest(self, body, subject="PO NL-100", sender=SENDER):
        return self.desk.ingest(make_mail(sender, subject, body))[0]

    def test_exact_template_writes_matching_erp_draft_and_audit(self):
        record = self.ingest("BRG-6205 | 12 szt.\nLUBE-46 | 24 l")
        self.assertEqual(record["status"], "draft")
        self.assertEqual(record["draft"]["lines"], [
            {"sku": "BRG-6205", "qty": 12, "unit": "pcs"},
            {"sku": "LUBE-46", "qty": 24, "unit": "l"},
        ])
        self.assertEqual(record["events"][-1]["detail"], self.desk.export_drafts()[0]["draft"])

    def test_repeat_and_different_content_under_same_po(self):
        original = self.ingest("BRG-6205 | 12 pcs")
        repeat, is_replay = self.desk.ingest(make_mail(SENDER, "PO NL-100", "BRG-6205 | 12 pcs"))
        latter = self.ingest("BRG-6205 | 40 pcs")
        self.assertTrue(is_replay)
        self.assertEqual(repeat["id"], original["id"])
        self.assertEqual(repeat["events"], original["events"])
        self.assertEqual(latter["status"], "duplicate")
        self.assertEqual(latter["draft"]["source_id"], original["id"])
        self.assertEqual(self.desk.export_drafts()[0]["lines"][0]["qty"], 12)

    def test_same_po_different_customer(self):
        self.ingest("BRG-6205 | 12 pcs")
        self.ingest("BRG-6205 | 42 pcs", sender="zakupy@vistula.example")
        self.assertEqual(len(self.desk.export_drafts()), 2)

    def test_concurrent_retries_and_po_collisions_have_one_draft(self):
        messages = [make_mail(SENDER, "PO NL-301", f"BRG-6205 | {qty} pcs") for qty in (12, 14)] * 8
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(self.desk.ingest, messages))
        self.assertEqual(sum(not replay for _, replay in outcomes), 2)
        self.assertEqual(self.desk.overview()["counts"], {"draft": 1, "duplicate": 1})
        self.assertEqual(len(self.desk.export_drafts()), 1)

    def test_write_failure_rolls_back_message_and_events(self):
        with patch.object(self.desk.erp, "create", side_effect=RuntimeError("simulated failure")):
            with self.assertRaises(RuntimeError):
                self.ingest("BRG-6205 | 12 pcs")
        self.assertEqual(self.desk.overview()["messages"], [])
        self.assertEqual(self.ingest("BRG-6205 | 12 pcs")["status"], "draft")

    def test_catalog_review_and_corrected_approval(self):
        record = self.ingest("BELT-A68 | 2 boxes")
        decision = {"action": "approve", "note": "Customer confirmed 12 pieces.", "po": "NL-100",
                    "lines": [line("BELT-A68", 2, "boxes")]}
        self.assertEqual(record["status"], "review")
        with self.assertRaisesRegex(ValueError, "Verify the source unit"):
            self.desk.resolve(record["id"], decision)
        decision["lines"] = [line("BELT-A68", 12, "pcs")]
        updated = self.desk.resolve(record["id"], decision)
        self.assertEqual(updated["status"], "draft")
        self.assertEqual(updated["assessment"]["lines"][0]["unit"], "boxes")
        self.assertEqual(updated["draft"]["lines"][0]["qty"], 12)
        self.assertEqual(updated["events"][-2]["kind"], "Operator approved")
        with self.assertRaises(Conflict):
            self.desk.resolve(record["id"], decision)

    def test_guards_block_amendments_and_unknown_senders(self):
        amendment = self.ingest("Correct the order: 10 pcs of BRG-6205", "Re: PO NL-100")
        unregistered = self.ingest("BRG-6205 | 12 pcs", sender="other@customer.example")
        for record in (amendment, unregistered):
            self.assertFalse(record["can_approve"])
            with self.assertRaises(Conflict):
                self.desk.resolve(record["id"], {"action": "approve", "note": "Checked."})
        updated = self.desk.resolve(amendment["id"], {"action": "close", "note": "Handed over to sales."})
        self.assertEqual(updated["status"], "closed")
        self.assertEqual(self.desk.export_drafts(), [])

    def test_eml_plain_text_and_attachments_gate_automation(self):
        raw = (ROOT / "data/sample.eml").read_bytes()
        parsed = parse_eml(raw)
        self.assertEqual(parsed.sender, "zakupy@vistula.example")
        self.assertEqual(self.desk.ingest(parsed)[0]["status"], "draft")
        mixed = (b"From: orders@nordline.example\nSubject: PO EX-12\n"
                 b"MIME-Version: 1.0\nContent-Type: multipart/mixed; boundary=piece\n\n"
                 b"--piece\nContent-Type: text/plain\n\nBRG-6205 | 12 pcs\n"
                 b"--piece\nContent-Type: application/pdf\n"
                 b"Content-Disposition: attachment; filename=order.pdf\n\ndummy\n--piece--\n")
        attachment = self.desk.ingest(parse_eml(mixed))[0]
        self.assertEqual(attachment["status"], "review")
        self.assertEqual(attachment["mail"]["attachments"], ["order.pdf"])

    def test_model_proposal_has_verbatim_evidence_and_never_auto_writes(self):
        self.desk.extractor = lambda _: ("NL-200", [line("SEAL-42", 18, "pcs"), line("LUBE-46", 28, "l")])
        record = self.ingest("Ship 18 pcs of SEAL-42 and 30 litres of LUBE-46.", "Purchase order NL-200")
        self.assertEqual(record["status"], "review")
        self.assertEqual(record["route"], "llm")
        self.assertEqual(len(record["assessment"]["lines"]), 1)
        self.assertEqual(record["assessment"]["lines"][0]["evidence"], record["mail"]["body"])
        self.assertTrue(any("LUBE-46" in item for item in record["assessment"]["reasons"]))
        self.assertEqual(self.desk.export_drafts(), [])

    def test_model_timeout_goes_to_review(self):
        with patch("orderdesk.intake.urlopen", side_effect=TimeoutError):
            model = LLMExtractor("http://127.0.0.1:8089/v1", "fixture")
            proposal = assess(make_mail(SENDER, "PO NL-100", "Send 12 pcs of SEAL-42."), model)
        self.assertFalse(proposal["auto"])
        self.assertIn("The model is unavailable or returned invalid structured data.", proposal["reasons"])

    def test_bad_model_schema_goes_to_review(self):
        response = {"choices": [{"finish_reason": "stop", "message": {"content": '{"po":"NL-100","lines":null}'}}]}
        with patch("orderdesk.intake.urlopen") as mock:
            mock.return_value.__enter__.return_value.read.return_value = json.dumps(response).encode()
            model = LLMExtractor("http://127.0.0.1:8089/v1", "fixture")
            with self.assertRaises(ModelError):
                model(make_mail(SENDER, "PO NL-100", "Send 12 pcs of SEAL-42."))

    def test_grounding_rejects_repeated_evidence_missing_po_and_decimal_substring(self):
        mail = make_mail(SENDER, "Purchase order", "12 pcs SEAL-42\n12 pcs SEAL-42\n1,20 l LUBE-46")
        po, items, issues = grounded(mail, "NL-404", [line("SEAL-42", 12, "pcs"), line("LUBE-46", 20, "l")])
        self.assertEqual((po, items), ("", []))
        self.assertEqual(len(issues), 3)

    def test_grounding_recovers_explicit_units_and_written_quantity(self):
        mail = make_mail(SENDER, "Order ED-8405", "FILT-035 / 8 pcs; BELT-A68 / 11 pcs")
        po, items, issues = grounded(mail, "ED-8405", [line("FILT-035", 8, ""), line("BELT-A68", 11, "")])
        self.assertEqual((po, [(item["sku"], item["qty"], item["unit"]) for item in items], issues),
                         ("ED-8405", [("FILT-035", 8, "pcs"), ("BELT-A68", 11, "pcs")], []))
        mail = make_mail(SENDER, "Zamówienie ED-8408", "Poproszę o dwadzieścia szt. BRG-6205.")
        _, items, issues = grounded(mail, "ED-8408", [line("BRG-6205", 20, "pcs")])
        self.assertEqual((len(items), issues), (1, []))

    def test_catalog_blocks_non_numeric_quantities_unknown_sku_and_stock(self):
        record = self.ingest("FILT-035 | 40 pcs")
        decision = {"action": "approve", "po": "NL-100", "note": "Checked."}
        for item, error in [
            (line("FILT-035", True, "pcs"), "whole quantity"),
            (line("FILT-035", 40, "pcs"), "snapshot shows 25"),
            (line("FILT-404", 4, "pcs"), "absent from"),
        ]:
            with self.subTest(item=item), self.assertRaisesRegex(ValueError, error):
                self.desk.resolve(record["id"], {**decision, "lines": [item]})

    def test_http_import_replay_details_and_export(self):
        with Server(("127.0.0.1", 0), self.desk) as server:
            background = threading.Thread(target=server.serve_forever)
            background.start()
            base = f"http://127.0.0.1:{server.server_port}"
            payload = json.dumps({"sender": SENDER, "subject": "PO NL-321", "body": "BRG-6205 | 10 pcs"})
            request = Request(f"{base}/api/messages", payload.encode(), {"Content-Type": "application/json"})
            try:
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 201)
                    message = json.load(response)["message"]
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.load(response)["replay"])
                with urlopen(f"{base}/api/messages/{message['id']}", timeout=3) as response:
                    self.assertEqual(json.load(response)["status"], "draft")
                with urlopen(f"{base}/api/erp", timeout=3) as response:
                    self.assertEqual(json.load(response)[0]["po"], "NL-321")
                with self.assertRaises(HTTPError) as error:
                    urlopen(f"{base}/api/messages/999", timeout=3)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
            finally:
                server.shutdown()
                background.join()


if __name__ == "__main__":
    unittest.main()
