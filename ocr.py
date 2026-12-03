import base64
import json
import logging
import os
from typing import Any

import anthropic
import config


# claude-sonnet-4-5 was retired on 2026-11-30 (API returns 404); this is its replacement
OCR_MODEL = "claude-sonnet-5-5"

RECEIPT_SCHEMA = {
    "type": "object",
    "properties": {
        "amount": {"type": "string"},
        "date": {"type": "string"},
        "currency": {"type": "string"},
    },
    "required": ["amount", "date", "currency"],
    "additionalProperties": False,
}


def _get_media_type(image_path: str) -> str:
    _, ext = os.path.splitext(image_path.lower())
    if ext in {".jpg", ".jpeg"}:
        return "image/jpeg"
    if ext == ".png":
        return "image/png"
    if ext == ".pdf":
        return "application/pdf"
    return "application/octet-stream"


def _clean_json_text(text: str) -> str:
    text = text.strip()
    if text.startswith("```json") and text.endswith("```"):
        text = text[len("```json"): -3].strip()
    elif text.startswith("```") and text.endswith("```"):
        text = text[3:-3].strip()
    return text


def extract_receipt_data(image_path: str) -> dict[str, str]:
    if not image_path or not os.path.exists(image_path):
        logging.error("OCR: image_path is missing or does not exist: %s", image_path)
        return {"amount": "", "date": ""}

    api_key = config.ANTHROPIC_API_KEY
    if not api_key:
        logging.error("OCR: ANTHROPIC_API_KEY is not configured")
        return {"amount": "", "date": "", "error": "ANTHROPIC_API_KEY не налаштований"}

    media_type = _get_media_type(image_path)
    try:
        with open(image_path, "rb") as image_file:
            encoded = base64.b64encode(image_file.read()).decode("utf-8")

        prompt = (
            "Це фото або скан фінансового документу: товарний чек, квитанція "
            "про оплату, банківська квитанція або інвойс. "
            "Витягни два значення:\n"
            "1. Суму операції/платежу/покупки (не комісію, не код авторизації, "
            "не номер картки чи рахунку). Якщо банківська квитанція — бери поле "
            "'Сума' транзакції, ігноруючи комісію.\n"
            "2. Дату операції у форматі ДД.ММ.РРРР (дата самої покупки/платежу, "
            "а не дата друку чи інша).\n"
            "3. Валюту суми як трилітерний код ISO 4217 (UAH, PLN, EUR, USD тощо). "
            "Визначай за символами та позначками на документі (zł, PLN, грн, ₴, €, $), "
            "а також за країною, мовою та адресою продавця.\n\n"
            "Відповідай ТІЛЬКИ у форматі JSON без жодного додаткового тексту:\n"
            '{"amount": "320.50", "date": "15.06.2026", "currency": "UAH"}\n\n'
            "Якщо суму, дату або валюту визначити неможливо — залиш відповідне поле "
            "порожнім рядком."
        )

        client = anthropic.Anthropic(api_key=api_key)

        if media_type == "application/pdf":
            content_block = {
                "type": "document",
                "source": {
                    "type": "base64",
                    "data": encoded,
                    "media_type": media_type,
                },
            }
        else:
            content_block = {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type,
                    "data": encoded,
                },
            }

        response = client.messages.create(
            model=OCR_MODEL,
            messages=[
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        content_block,
                    ],
                }
            ],
            # thinking tokens count toward max_tokens, so leave room beyond the short JSON
            max_tokens=4000,
            output_config={
                # simple extraction: little thinking needed
                "effort": "low",
                # guarantees the text block is valid JSON with these fields
                "format": {"type": "json_schema", "schema": RECEIPT_SCHEMA},
            },
        )

        if response.stop_reason == "refusal":
            logging.error("OCR: model declined the request for image %s", image_path)
            return {"amount": "", "date": "", "error": "модель відмовилась обробити документ"}

        # the response may start with a (thinking) block; take the text block
        raw_text = next((b.text for b in response.content if b.type == "text"), "")
        if not raw_text:
            logging.error("OCR: no text in response (stop_reason=%s)", response.stop_reason)
            return {"amount": "", "date": "", "error": "порожня відповідь моделі"}
        cleaned_text = _clean_json_text(raw_text)

        parsed = json.loads(cleaned_text)
        amount = str(parsed.get("amount", ""))
        date = str(parsed.get("date", ""))
        currency = str(parsed.get("currency", "") or "").strip().upper()
        return {"amount": amount.replace(".", ","), "date": date, "currency": currency}
    except anthropic.APIStatusError as e:
        logging.exception("OCR: Anthropic API error for image %s", image_path)
        message = getattr(e, "message", "") or str(e)
        if "credit balance" in message.lower():
            reason = "закінчився баланс Anthropic API"
        elif e.status_code in (401, 403):
            reason = "невірний або неактивний ANTHROPIC_API_KEY"
        else:
            reason = f"помилка Anthropic API ({e.status_code})"
        return {"amount": "", "date": "", "error": reason}
    except Exception:
        logging.exception("OCR: failed to extract receipt data from image %s", image_path)
        return {"amount": "", "date": ""}
