import unittest
import asyncio
from unittest.mock import patch, MagicMock

from app.ai_agent.gemini_brain import (
    extract_order_quantity_number,
    build_ready_package_sequence,
    evaluate_id_card_workflow,
    detect_sample_photos_to_send,
    detect_saved_media_to_send,
    has_customer_consented_or_requested_photos,
    process_customer_message,
    get_package_sample_images,
    VOICE_PACKAGE_SPECIAL_OFFER,
)
from app.database import init_db, set_conversation_order_quantity


class TestPhotoAndVoiceGating(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def test_01_quantity_under_100_phrases_never_extract_100(self):
        self.assertIsNone(extract_order_quantity_number("১০০ এর কম"))
        self.assertIsNone(extract_order_quantity_number("১০০ পিসের কম লাগবে"))
        self.assertIsNone(extract_order_quantity_number("১০০ টার কম বানাবো"))
        self.assertIsNone(extract_order_quantity_number("less than 100 pcs"))
        self.assertEqual(extract_order_quantity_number("১০০ এর কম, ৫০ পিস বানাবো"), 50)
        self.assertEqual(extract_order_quantity_number("একশো পিস"), 100)
        self.assertEqual(extract_order_quantity_number("১০০ পিস"), 100)

    def test_02_voice_only_for_100_or_above(self):
        for qty in [None, 30, 40, 50, 79, 80, 90, 99]:
            seq = build_ready_package_sequence(quantity=qty, customer_name="Rahim", workspace_id=1)
            voices = [item for item in seq if item.get("type") == "voice"]
            self.assertEqual(len(voices), 0, f"Voice must NOT be sent for quantity={qty}")

        for qty in [100, 101, 150, 200]:
            seq = build_ready_package_sequence(quantity=qty, customer_name="Rahim", workspace_id=1)
            voices = [item for item in seq if item.get("type") == "voice"]
            self.assertEqual(len(voices), 1, f"Voice MUST be sent for quantity={qty}")
            self.assertEqual(voices[0]["url"], VOICE_PACKAGE_SPECIAL_OFFER)

    def test_03_detect_saved_media_never_sends_package_voice_under_100(self):
        pkg_imgs = get_package_sample_images(workspace_id=1)
        for qty in [None, 30, 50, 80, 90, 99]:
            res = detect_saved_media_to_send(
                user_msg="প্যাকেজের ছবি দেন",
                bot_reply="জি স্যার অবশ্যই দিচ্ছি।",
                workspace_id=1,
                matched_images=pkg_imgs,
                has_customer_image=False,
                order_quantity=qty,
            )
            self.assertEqual(res["voice_url"], "", f"detect_saved_media_to_send must NOT send package voice for qty={qty}")

        res_100 = detect_saved_media_to_send(
            user_msg="প্যাকেজের ছবি দেন",
            bot_reply="জি স্যার অবশ্যই দিচ্ছি।",
            workspace_id=1,
            matched_images=pkg_imgs,
            has_customer_image=False,
            order_quantity=100,
        )
        self.assertEqual(res_100["voice_url"], VOICE_PACKAGE_SPECIAL_OFFER)

    def test_04_workflow_under_100_never_dispatches_package_voice(self):
        under_100_msgs = [
            [],
            [{"sender": "user", "content": "৪০ পিস আইডি কার্ড বানাবো"}],
            [{"sender": "user", "content": "৫০ পিস লাগবে"}],
            [{"sender": "user", "content": "৮০ পিস বানাবো"}],
            [{"sender": "user", "content": "৯০ পিস দরকার"}],
            [{"sender": "user", "content": "১০০ পিসের কম লাগবে"}],
            [
                {"sender": "user", "content": "১০০ পিস লাগবে"},
                {"sender": "user", "content": "না ভাই, ১০০ এর কম হবে"},
            ],
        ]
        for idx, hist in enumerate(under_100_msgs):
            sid = f"test_under100_{idx}"
            if idx == len(under_100_msgs) - 1:
                set_conversation_order_quantity(sid, 100, workspace_id=1)
            res = evaluate_id_card_workflow(
                message_text="রেডি প্যাকেজের ছবি দিন",
                conversation_history=hist,
                customer_name="Kamal",
                workspace_id=1,
                sender_id=sid,
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["response_source"], "ready_package_dispatch")
            voices = [item for item in res["media_sequence"] if item.get("type") == "voice"]
            self.assertEqual(len(voices), 0, f"Unexpected voice sent for history={hist}")

    def test_05_workflow_100_plus_dispatches_package_voice(self):
        for idx, qty_text in enumerate(["১০০ পিস বানাবো", "১২০ পিস লাগবে", "একশো পিস দরকার", "200 pcs"]):
            res = evaluate_id_card_workflow(
                message_text="রেডি প্যাকেজের ছবি দিন",
                conversation_history=[{"sender": "user", "content": qty_text}],
                customer_name="Kamal",
                workspace_id=1,
                sender_id=f"test_100plus_{idx}",
            )
            self.assertIsNotNone(res)
            self.assertEqual(res["response_source"], "ready_package_dispatch")
            voices = [item for item in res["media_sequence"] if item.get("type") == "voice"]
            self.assertEqual(len(voices), 1, f"Expected voice for qty_text={qty_text}")
            self.assertEqual(voices[0]["url"], VOICE_PACKAGE_SPECIAL_OFFER)

    def test_06_no_unsolicited_photos_in_workflow_consent_or_detector(self):
        non_photo_queries = [
            "ছবি দিতে কত দিন লাগবে?",
            "ছবি তো এখন রেডি নেই",
            "আইডি কার্ডের ছবি কিভাবে পাঠাবো?",
            "কার্ডের ছবি কোথায় দিবো?",
            "ছবি ছাড়া আইডি কার্ড হবে?",
            "ছবি কি লাগবে?",
            "শুধু কার্ড বানাবো ৫০ পিস",
            "শুধু ফিতা নিব ৮০ পিস",
            "কার্ড কভার ছাড়া শুধু কার্ড করবো",
            "রেডি প্যাকেজের দাম কত?",
            "প্যাকেজের হিসাব দিন",
            "স্যাম্পল ছাড়া সরাসরি অর্ডার করবো",
            "স্যাম্পল লাগবে না",
            "প্যাকেজ ৩ এর দাম কত?",
            "ডিজাইন আপনারা করে দিবেন?",
        ]
        for q in non_photo_queries:
            self.assertFalse(
                has_customer_consented_or_requested_photos(q),
                f"Consent verifier wrongly returned True for: {q}",
            )
            wf_res = evaluate_id_card_workflow(message_text=q, customer_name="Karim", workspace_id=1)
            if wf_res is not None:
                self.assertEqual(len(wf_res.get("matched_images", [])), 0, f"Workflow sent unsolicited images for: {q}")
                img_items = [i for i in wf_res.get("media_sequence", []) if i.get("type") == "images"]
                self.assertEqual(len(img_items), 0, f"Workflow sent media_sequence images for: {q}")

            det_imgs = detect_sample_photos_to_send(
                user_msg=q,
                conversation_history=[],
                bot_reply="জি স্যার, আপনার প্যাকেজ ও ছবি অনুযায়ী কাজ শুরু করে দিচ্ছি। নিচে দেওয়া হলো।",
                workspace_id=1,
            )
            self.assertEqual(det_imgs, [], f"Detector sent unsolicited images for: {q}")

    def test_07_quantity_answer_after_card_question_or_non_consent_never_sends_photos(self):
        qty_ask_hist = [
            {"sender": "user", "content": "আইডি কার্ড বানাবো"},
            {"sender": "bot", "content": "জি স্যার, আপনি আইডি কার্ড কত পিস বানাবেন?"},
        ]
        for msg in ["হ্যাঁ ৫০ পিস বানাবো", "জি স্যার ১০০ পিস", "ঠিক আছে দাম কত?"]:
            self.assertFalse(
                has_customer_consented_or_requested_photos(msg, conversation_history=qty_ask_hist),
                f"Answering quantity/price after card question wrongly granted photo consent: {msg}",
            )

        photo_offer_hist = [
            {"sender": "user", "content": "৫০ পিস বানাবো"},
            {"sender": "bot", "content": "জি স্যার, আমি কি আমাদের কার্ড, ফিতা ও কভারের স্যাম্পল ছবিগুলো পাঠাবো স্যার?"},
        ]
        for msg in ["জি না", "আচ্ছা দাম কত?", "হ্যাঁ ৫০ পিসের দাম কত পরবে?", "জি পরে জানাবো", "আচ্ছা ডেলিভারি চার্জ কত?"]:
            self.assertFalse(
                has_customer_consented_or_requested_photos(msg, conversation_history=photo_offer_hist),
                f"Non-consent reply wrongly granted photo consent: {msg}",
            )
            wf_res = evaluate_id_card_workflow(message_text=msg, conversation_history=photo_offer_hist, workspace_id=1)
            if wf_res is not None:
                self.assertEqual(len(wf_res.get("matched_images", [])), 0, f"Sent images on non-consent: {msg}")

    async def test_08_gemini_bot_reply_never_sends_unsolicited_photos_or_under100_voice(self):
        mock_resp = MagicMock()
        mock_resp.text = (
            "জি স্যার, আপনার ৫০ পিসের প্যাকেজের হিসাব ও নিয়ম নিচে দেওয়া হলো। "
            "ছবিগুলো দিলে কাজ শুরু করে দিচ্ছি। [Image: /static/uploads/package/IMG-20260114-WA0057.jpg]"
        )
        mock_client = MagicMock()
        mock_client.models.generate_content.return_value = mock_resp

        with patch("app.database.is_conversation_ai_active", return_value=True), \
             patch("app.ai_agent.gemini_brain.get_setting", return_value="fake_api_key"), \
             patch("app.ai_agent.gemini_brain.genai.Client", return_value=mock_client):
            res = await process_customer_message(
                message_text="কুরিয়ার চার্জ ও প্যাকেজ অর্ডার প্রসেস জানতে চাই",
                conversation_history=[{"sender": "user", "content": "৫০ পিস বানাবো"}],
                sender_id="test_unsolicited_user_01",
                customer_name="Hasan",
                workspace_id=1,
            )
        self.assertNotEqual(res.get("response_source"), "admin_takeover_silence")
        self.assertEqual(res.get("matched_images", []), [])
        self.assertEqual(res.get("voice_url", ""), "")
        self.assertNotIn("/static/uploads/", res.get("reply_text", ""))


if __name__ == "__main__":
    unittest.main()
