"""Live smoke test, run by the pipeline inside the deployed converter container."""

import asyncio
import json
import logging
import os
import sys
import time
import traceback
from urllib.parse import unquote, urlsplit

import httpx
from dotenv import dotenv_values

from config import get_settings
from src.services import MongoDBService, get_bedrock_service
from src.services.llm_field_mapper import LLMFieldMapper

CONFIG_IDS = [
    "MT103_to_JSON",
    "pacs.008_to_JSON",
    "ISO8583_0200_to_JSON",
    "JSON_to_pacs.008",
    "JSON_to_cain.001",
]

# Latin beneficiary name on a JPY payment: fails the Japan rule, so the agent is called.
JAPAN_PAYMENT = """{1:F01DEUTDEFFAXXX0000000000}{2:I103BOTKJPJTXXXXN}{4:
:20:SMOKE-TEST-001
:23B:CRED
:32A:250115JPY45000000,00
:50K:/DE89370400440532013000
VOLKSWAGEN AG
WOLFSBURG
GERMANY
:57A:BOTKJPJT
:59:/JP1234567890123456789012
DENSO CORPORATION
AICHI 448-8661
JAPAN
:70:SMOKE TEST ELECTRONIC COMPONENTS
:71A:SHA
-}"""

SECRET_ENV_VARS = (
    "MONGODB_URI",
    "VOYAGE_API_KEY",
    "SOLANA_RPC_ENDPOINT",
    "SOLANA_PRIVATE_KEY",
    "SOLANA_PRIVATE_KEY_2",
)
DOTENV_SECRETS = {name.upper(): value for name, value in dotenv_values(".env").items()}


def redact(text):
    secrets = {
        name: os.environ.get(name) or DOTENV_SECRETS.get(name) for name in SECRET_ENV_VARS
    }
    # Drivers can quote the password without the rest of the URI.
    try:
        password = urlsplit(secrets["MONGODB_URI"] or "").password
    except ValueError:
        password = None
    secrets["MONGODB_PASSWORD"] = password
    secrets["MONGODB_PASSWORD_DECODED"] = unquote(password) if password else None
    for name, value in secrets.items():
        if value:
            text = text.replace(value, f"<{name}>")
    return text


def print_redacted_traceback(kind, error, trace):
    sys.stderr.write(redact("".join(traceback.format_exception(kind, error, trace))))


class RedactingHandler(logging.StreamHandler):
    def emit(self, record):
        try:
            self.stream.write(redact(self.format(record)) + self.terminator)
            self.flush()
        except Exception:
            self.handleError(record)


# This output lands in the Drone log, which does not mask the app's secrets.
sys.excepthook = print_redacted_traceback
logging.basicConfig(handlers=[RedactingHandler()], force=True)

settings = get_settings()
CONVERTER_URL = f"http://localhost:{settings.api_port}"
AGENT_URL = f"{settings.payment_agent_url}/api/v1/payment-agent"


def wait_for_services():
    """The sidecars have no readiness probe, so a finished rollout does not mean they are listening."""
    for url in (f"{CONVERTER_URL}/health", f"{AGENT_URL}/health"):
        for _ in range(30):
            try:
                httpx.get(url, timeout=2).raise_for_status()
                break
            except httpx.HTTPError:
                time.sleep(2)
        else:
            raise AssertionError(f"{url} did not come up")
    print("ok  converter and agent are up")


def check_agent_dependencies():
    """Runs inside the agent server: its searches, embeddings and model."""
    response = httpx.get(f"{AGENT_URL}/health/deep", timeout=120)
    assert response.is_success, f"Agent deep health failed: {response.text}"
    print("ok  agent searches and model")


async def check_configs():
    mongodb = MongoDBService(settings.mongodb_uri, settings.database_name)
    for config_id in CONFIG_IDS:
        assert await mongodb.get_config(config_id), f"Missing conversion config {config_id}"
    print(f"ok  {len(CONFIG_IDS)} conversion configs")


def check_models():
    bedrock = get_bedrock_service(settings.aws_default_region)
    for model_id in (settings.ai_model_haiku, LLMFieldMapper.MODEL_ID):
        assert bedrock.invoke_model(model_id, "Reply OK", max_tokens=5)["content"], f"No reply from {model_id}"
        print(f"ok  model {model_id}")


def check_agent_flow():
    """Converter -> agent, up to the human review pause, so no correction is applied."""
    url = f"{CONVERTER_URL}/PaymentRail/PRAIL-SESSION-DEFAULT/OutboundTransaction/Initiate"
    body = {"sourceFormat": "MT103", "targetFormat": "pacs.008", "message": JAPAN_PAYMENT, "useAi": False}
    seen = []
    with httpx.stream("POST", url, json=body, timeout=120) as response:
        response.raise_for_status()
        for line in response.iter_lines():
            if not line.startswith("data: "):
                continue
            event = json.loads(line[6:])
            seen.append(event.get("type"))
            assert event.get("type") != "error", f"Pipeline error: {event.get('message')}"
            if event.get("type") == "review_required":
                assert event.get("proposed_value"), "Agent proposed no value"
                print(f"ok  agent flow, proposed {event['proposed_value']}")
                return
    raise AssertionError(f"Agent never asked for review. Events: {seen}")


wait_for_services()
check_agent_dependencies()
asyncio.run(check_configs())
check_models()
check_agent_flow()
